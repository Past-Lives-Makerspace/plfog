"""BDD specs for guided tours around pages the feature gate refuses (#1954): a tour leaves those stops
out, and Home's tour banner names the spaces map only to a member whose tour stops there."""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.urls import resolve, reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory
from core import feature_access
from core.features import FEATURES, Feature, FeatureState, feature_owning
from core.tours import TOURS, Tour, TourStep, _tour_payload
from hub.feature_gate import refusing_feature
from membership.models import Member
from tests.features import set_feature
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

SPACES_STOP = "The Spaces Map"
VOTING_STOP = "Guild Voting"
ORIENTATION_STOP = "Book an Orientation"
BANNER_WITH_MAP = "guild voting, the spaces map and how to book an orientation."
BANNER_WITHOUT_MAP = "guild voting and how to book an orientation."


def _member(name: str, **fields: Any) -> Member:
    user = User.objects.create_user(username=name, email=f"{name}@example.com", password="p")
    member = Member.objects.get(user=user)
    for field, value in {"welcome_dismissed_at": timezone.now(), **fields}.items():
        setattr(member, field, value)
    member.save()
    return member


def _client(member: Member) -> Client:
    client = Client()
    client.force_login(member.user)
    return client


def _member_tour(member: Member) -> list[dict[str, Any]]:
    """The member tour's stops as Home serves them, middleware and all."""
    return _client(member).get(f"{reverse('hub_home')}?tour=member-welcome").context["tour_json"]["steps"]


def _titles(steps: list[dict[str, Any]]) -> list[str]:
    return [step["title"] for step in steps]


def _request(member: Member) -> Any:
    request = RequestFactory().get("/")
    request.user = member.user
    return request


def _owns(feature: Feature, path: str) -> bool:
    return feature_owning(resolve(path).view_name) == feature


@pytest.fixture(autouse=True)
def _guild():
    # The orientation stop after Spaces needs a guild to open.
    return GuildFactory(name="Refused Stops Guild")


def describe_the_member_tour():
    def describe_with_spaces_for_admins_and_chosen_people():
        @pytest.fixture(autouse=True)
        def _chosen_people():
            set_feature("spaces", FeatureState.CHOSEN)

        def it_goes_from_voting_to_orientations_for_a_member_who_is_not_chosen():
            member = _member("rs-plain")
            steps = _member_tour(member)
            titles = _titles(steps)
            assert SPACES_STOP not in titles
            assert titles.index(ORIENTATION_STOP) == titles.index(VOTING_STOP) + 1
            client = _client(member)
            for title in (VOTING_STOP, ORIENTATION_STOP):
                assert client.get(steps[titles.index(title)]["navigate"]).status_code == 200

        def it_resumes_on_the_stop_after_the_one_left_out():
            client = _client(_member("rs-resume"))
            steps = client.get(f"{reverse('hub_home')}?tour=member-welcome").context["tour_json"]["steps"]
            index = _titles(steps).index(ORIENTATION_STOP)
            page = client.get(f"{steps[index]['navigate']}?tour=member-welcome&step={index}")
            payload = page.context["tour_json"]
            assert payload["steps"][payload["resume_step"]]["title"] == ORIENTATION_STOP

        def it_keeps_the_stop_for_a_chosen_member():
            member = _member("rs-chosen")
            feature_access.grant("spaces", member, by=_member("rs-granter").user)
            assert SPACES_STOP in _titles(_member_tour(member))

        def it_keeps_the_stop_for_an_admin():
            assert SPACES_STOP in _titles(_member_tour(_member("rs-admin", fog_role=Member.FogRole.ADMIN)))

    @pytest.mark.parametrize("state", [FeatureState.ON, FeatureState.SOON, FeatureState.HIDDEN])
    def it_keeps_the_stop_for_everyone_while_the_page_still_opens(state: str):
        set_feature("spaces", state)
        assert SPACES_STOP in _titles(_member_tour(_member("rs-open")))

    def it_leaves_out_later_stops_on_the_same_refused_page():
        set_feature("catalog", FeatureState.CHOSEN)
        titles = _titles(_member_tour(_member("rs-catalog")))
        assert "Browse Classes" not in titles
        assert "Each Card Is a Class" not in titles
        assert titles[titles.index("Your Get Started List") + 1] == "Calendar"


def describe_every_tour_and_feature():
    @pytest.mark.parametrize("tour", TOURS.values(), ids=lambda tour: tour.key)
    @pytest.mark.parametrize("feature", [f for f in FEATURES if f.pages], ids=lambda feature: feature.key)
    def it_leaves_out_exactly_the_stops_on_the_refused_pages(feature: Feature, tour: Tour):
        # A member with something for every tour's stops: a guild, a class and an open class to register for.
        member = _member("rs-every")
        GuildFactory(name="Every Tour Guild", guild_lead=member)
        ClassOfferingFactory(instructor=member)
        everything = _tour_payload(_request(member), tour, member, autostart=True)["steps"]
        set_feature(feature.key, FeatureState.CHOSEN)
        kept = _tour_payload(_request(member), tour, member, autostart=True)["steps"]
        assert kept == [step for step in everything if not _owns(feature, step["page_path"])]

    def it_leaves_out_the_opening_stops_of_a_tour_that_starts_on_a_refused_page():
        set_feature("spaces", FeatureState.CHOSEN)
        member = _member("rs-entry")
        tour = Tour(
            key="member-welcome",  # a registered key so state_url reverses
            title="Spaces First",
            entry_url_name="hub_spaces",
            audience=lambda member: True,
            steps=(
                TourStep(target=None, title="On Spaces", body="x"),
                TourStep(target=None, title="On Home", body="x", navigate="hub_home"),
            ),
        )
        assert _titles(_tour_payload(_request(member), tour, member, autostart=True)["steps"]) == ["On Home"]


def describe_refusing_feature():
    def it_leaves_the_class_catalog_open_on_the_public_host():
        set_feature("catalog", FeatureState.CHOSEN)
        request = _request(_member("rs-public"))
        refused = refusing_feature(request, "classes:public_list")
        assert refused is not None and refused.key == "catalog"
        request.surface = "public"
        assert refusing_feature(request, "classes:public_list") is None


def describe_the_home_banner():
    def _banner(member: Member) -> str:
        # My Home: an admin lands on the Admin tab, which carries no banner.
        content = _client(member).get(f"{reverse('hub_home')}?tab=mine").content.decode()
        start = content.index("pl-tour-banner__lead")
        return content[start : content.index("</p>", start)]

    def it_leaves_out_the_spaces_map_for_a_member_who_cannot_open_it():
        set_feature("spaces", FeatureState.CHOSEN)
        assert BANNER_WITHOUT_MAP in _banner(_member("rs-banner-plain"))

    def it_names_the_spaces_map_to_a_chosen_member():
        set_feature("spaces", FeatureState.CHOSEN)
        member = _member("rs-banner-chosen")
        feature_access.grant("spaces", member, by=_member("rs-banner-granter").user)
        assert BANNER_WITH_MAP in _banner(member)

    def it_names_the_spaces_map_to_an_admin():
        set_feature("spaces", FeatureState.CHOSEN)
        assert BANNER_WITH_MAP in _banner(_member("rs-banner-admin", fog_role=Member.FogRole.ADMIN))

    @pytest.mark.parametrize("state", [FeatureState.ON, FeatureState.SOON, FeatureState.HIDDEN])
    def it_names_the_spaces_map_to_everyone_while_the_page_still_opens(state: str):
        set_feature("spaces", state)
        assert BANNER_WITH_MAP in _banner(_member("rs-banner-open"))
