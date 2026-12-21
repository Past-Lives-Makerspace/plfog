"""Browser flow for Admins and chosen people (#1815).

An admin puts Spaces in the new state, adds a member on the Spaces card by searching their name in
the house member picker, then removes them after the confirm. A plain member who is not chosen is
refused the Spaces page.
"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.urls import reverse
from playwright.sync_api import expect

from core.models import FeatureAccess
from membership.models import Member
from tests.features import for_chosen_people
from tests.membership.factories import MembershipPlanFactory

ADMIN_EMAIL = "features-admin@example.com"
PLAIN_EMAIL = "features-plain@example.com"


def _person(email: str, name: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    member = User.objects.create_user(username=email, email=email).member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = name
    member.preferred_name = ""
    member.save(update_fields=["status", "fog_role", "full_legal_name", "preferred_name"])
    return member


def describe_choosing_people_for_a_feature():
    def it_adds_a_member_by_search_and_removes_them_after_a_confirm(page, live_server, login_via_code):
        _person(ADMIN_EMAIL, "Ada Admin", fog_role=Member.FogRole.ADMIN)
        chosen = _person("features-kit@example.com", "Kit Chosen")
        _person("features-lou@example.com", "Lou Other")
        for_chosen_people("spaces")
        login_via_code(ADMIN_EMAIL)

        page.goto(f"{live_server.url}{reverse('hub_admin_features')}")
        card = page.locator('[data-feature-card="spaces"]')
        expect(card.get_by_label("Admins and chosen people")).to_be_checked()
        people = card.locator('[data-feature-people="spaces"]')
        expect(people).to_be_visible()
        expect(people.locator("[data-feature-people-none]")).to_be_visible()

        box = people.get_by_role("combobox")
        box.fill("kit")
        expect(people.locator('[data-member-option="Kit Chosen"]')).to_be_visible()
        expect(people.locator('[data-member-option="Lou Other"]')).to_be_hidden()
        people.locator('[data-member-option="Kit Chosen"]').click()
        expect(box).to_have_value("Kit Chosen")
        people.locator("[data-feature-person-add]").click()

        row = page.locator(f'[data-feature-card="spaces"] [data-feature-person="{chosen.pk}"]')
        expect(row).to_be_visible()
        expect(row).to_contain_text("Kit Chosen")
        assert FeatureAccess.objects.filter(feature_key="spaces", member=chosen).exists()

        row.locator("[data-feature-person-remove]").click()
        dialog = page.get_by_role("dialog").filter(has_text="Remove Kit Chosen?")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Remove").click()

        expect(page.locator(f'[data-feature-card="spaces"] [data-feature-person="{chosen.pk}"]')).to_have_count(0)
        expect(page.locator('[data-feature-card="spaces"] [data-feature-people-none]')).to_be_visible()
        assert not FeatureAccess.objects.exists()

    def it_shows_the_chosen_people_part_when_the_state_is_picked(page, live_server, login_via_code):
        _person(ADMIN_EMAIL, "Ada Admin", fog_role=Member.FogRole.ADMIN)
        login_via_code(ADMIN_EMAIL)

        page.goto(f"{live_server.url}{reverse('hub_admin_features')}")
        card = page.locator('[data-feature-card="voting"]')
        people = card.locator('[data-feature-people="voting"]')
        expect(people).to_be_hidden()
        card.get_by_label("Admins and chosen people").check()
        expect(people.locator("[data-feature-people-save-first]")).to_be_visible()


def describe_the_spaces_page_in_the_new_state():
    def it_refuses_a_plain_member(page, live_server, login_via_code):
        _person(PLAIN_EMAIL, "Pat Plain")
        for_chosen_people("spaces")
        login_via_code(PLAIN_EMAIL)

        response = page.goto(f"{live_server.url}{reverse('hub_spaces')}")
        assert response is not None and response.status == 403
        page.goto(f"{live_server.url}{reverse('hub_home')}")
        expect(page.locator('nav.hub-sidebar__nav a[href="/spaces/"]')).to_have_count(0)
