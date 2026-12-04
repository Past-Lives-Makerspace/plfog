"""My Hours for a Limited Tour Guide (#1451): no tab, a card in place of the editor, and every hours post a 403.

Only Full Tour Guides have tour hours. A Limited Tour Guide who also gives orientations keeps My Hours
for those, with no Tours hours. Names are factory strings no changelog could contain (STANDARDS.md 8).
"""

from __future__ import annotations

import pytest
from django.urls import reverse

from membership.models import Member
from tests.membership.factories import GuildFactory, MemberFactory, OrientationTypeFactory
from tests.tours.conftest import make_guide, make_limited_guide, signed_in

pytestmark = pytest.mark.django_db

MY_HOURS = reverse("hours:my_hours")
UPCOMING = reverse("tours:upcoming")
TAB = 'data-tours-tab="hours"'
#: Every post My Hours takes, and the two tour hours settings the Tours app saves.
HOURS_POSTS = (
    reverse("hours:save"),
    reverse("hours:dates_add"),
    reverse("hours:open_all"),
    reverse("hours:day_off_save"),
    reverse("hours:day_off_delete", args=[1]),
    reverse("tours:notice_save"),
    reverse("tours:confirm_mode_save"),
)


def describe_the_my_hours_tab():
    def it_is_hidden_from_a_limited_tour_guide():
        assert TAB not in signed_in(make_limited_guide()).get(UPCOMING).content.decode()

    def it_shows_for_a_full_tour_guide_and_an_admin_without_full():
        admin = MemberFactory(full_legal_name="Ada Admin", fog_role=Member.FogRole.ADMIN)
        for member in (make_guide(), admin):
            assert TAB in signed_in(member).get(UPCOMING).content.decode()


def describe_my_hours_for_a_limited_tour_guide():
    def it_shows_the_full_tour_guides_card_with_no_editor():
        response = signed_in(make_limited_guide()).get(MY_HOURS)
        content = response.content.decode()
        assert response.status_code == 200
        assert "data-hours-limited-guide" in content
        assert "Tour Hours Are for Full Tour Guides" in content
        assert f'href="{UPCOMING}" data-hours-limited-tours>Go to Tours →</a>' in content
        assert "pl-my-hours" not in content

    def it_403s_every_hours_post():
        client = signed_in(make_limited_guide())
        assert [client.post(url).status_code for url in HOURS_POSTS] == [403] * len(HOURS_POSTS)

    def it_sends_the_old_tours_hours_tab_to_the_card():
        assert signed_in(make_limited_guide()).get(reverse("tours:hours"))["Location"] == MY_HOURS

    def it_still_403s_a_member_who_gives_no_tours():
        assert signed_in(MemberFactory()).get(MY_HOURS).status_code == 403

    def it_gives_a_full_tour_guide_the_editor_with_tours():
        response = signed_in(make_guide()).get(MY_HOURS)
        assert "data-hours-limited-guide" not in response.content.decode()
        assert response.context["page"].gives_tours is True


def describe_a_limited_tour_guide_who_gives_orientations():
    def it_keeps_my_hours_for_orientations_with_no_tours():
        person = make_limited_guide(full_legal_name="Orla Orientor")
        OrientationTypeFactory(guild=GuildFactory(name="Quillwork Guild", guild_lead=person), name="Quill basics")
        response = signed_in(person).get(MY_HOURS)
        assert response.status_code == 200
        assert "data-hours-limited-guide" not in response.content.decode()
        assert response.context["page"].gives_tours is False
        assert [kind.key for kind in response.context["page"].kinds if kind.key == "tours"] == []
