"""Search covers everything it promises (#1477 part 2), so a new feature, help key, Settings section or tools card
that forgets its index entry, its keywords or its one line fails here.

Four sources: every feature in ``core.guidance.GUIDANCE``; every help key, which either sits on a page (``page``) or
is listed in ``NO_PAGE``, held to the templates that stamp it; every ``<h2>`` on the Settings page, each mapped to the
control its entry rings; and every card in ``hub.views.ADMIN_TOOL_SECTIONS``.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client, RequestFactory
from django.urls import reverse

from core.guidance import GUIDANCE, PAGE_NAMES, TAB_NAMES
from core.help_registry import HELP_KEYS, KEY_PATTERN, NO_PAGE
from core.search import GATES, SearchEntry, help_pages, index_for, tool_entries
from hub.view_as import ViewAs, compute_actual_roles
from hub.views import ADMIN_TOOL_SECTIONS, ToolsPage
from plfog.changelog import AUDIENCES
from tests.hub.help_keys_spec import _referenced_keys
from classes.factories import ClassOfferingFactory
from membership.models import AdminCapability, Member
from tests.membership.factories import GuildFactory, MembershipPlanFactory

#: Every heading on the Settings page and the control its search entry rings. A new section is a new ``<h2>``, which
#: fails :func:`it_maps_every_settings_heading_to_an_entry` until it is mapped here to an entry that rings it.
SETTINGS_SECTIONS = {
    "Edit Your Profile": "settings.profile",
    "Member Directory": "account.directory",
    "Spaces Map": "account.spaces-map",
    "Website": "settings.contact-methods",
    "Social": "settings.contact-methods",
    "Other Contact Methods": "settings.contact-methods",
    "Open for Commissions": "account.commissions",
    "Marketing Opportunities": "account.marketing",
    "Instructor Profile": "account.instructor-profile",
    "My Skills": "settings.skills",
    "Notifications": "settings.notifications",
    "Guided Tours": "account.guided-tours",
    "Guild Updates": "settings.your-guilds",
    "Get paid automatically": "account.payouts",
    "Your earnings": "account.payouts",
    "Manage Email Addresses": "settings.email-addresses",
    "Signed In Devices": "account.devices",
    "Danger Zone": "account.delete",
}


def describe_every_feature():
    def it_has_keywords_and_a_summary():
        bare = [key for key, guidance in GUIDANCE.items() if not (guidance.keywords and guidance.summary)]
        assert not bare, f"features with no keywords or no summary: {bare}"


def describe_every_help_key():
    def it_sits_on_a_page_or_is_listed_as_on_none():
        paged = {key for key, entry in HELP_KEYS.items() if "page" in entry}
        assert not paged & NO_PAGE
        assert paged | NO_PAGE == set(HELP_KEYS), set(HELP_KEYS) - paged - NO_PAGE

    def it_has_a_page_exactly_when_a_template_stamps_it():
        stamped = {key for _, key in _referenced_keys()}
        paged = {key for key, entry in HELP_KEYS.items() if "page" in entry}
        assert paged == stamped, (
            f"stamped with no page: {stamped - paged}; a page but stamped nowhere: {paged - stamped}"
        )

    def it_names_a_known_place_audience_gate_and_keywords():
        for key, entry in HELP_KEYS.items():
            if "page" not in entry:
                continue
            page = entry["page"]
            assert page.keywords, key
            assert page.url_name in PAGE_NAMES, key
            assert all(tab in TAB_NAMES for tab in (page.query or {}).values()), key
            assert page.audiences and set(page.audiences) <= set(AUDIENCES), key
            assert not page.requires or page.requires in GATES, key

    def it_is_an_entry_of_its_own_or_the_feature_of_the_same_key():
        paged = {key for key, entry in HELP_KEYS.items() if "page" in entry}
        listed = {guidance.key for guidance in help_pages()}
        assert listed == paged - set(GUIDANCE)
        assert all(guidance.target == guidance.key and guidance.what for guidance in help_pages())


def _all_flags_page() -> ToolsPage:
    flags = {card.flag: True for _, cards in ADMIN_TOOL_SECTIONS for card in cards}
    guild_tools: Any = SimpleNamespace(selected=SimpleNamespace(name="Ceramics"))
    return ToolsPage("Admin Tools", guild_tools, flags, True)


def describe_every_tools_card():
    def it_has_a_summary_keywords_and_a_target_in_the_key_grammar():
        for _, cards in ADMIN_TOOL_SECTIONS:
            for card in cards:
                assert card.summary and card.keywords, card.key
                assert KEY_PATTERN.match(card.target) and KEY_PATTERN.match(card.search_key), card.key

    def it_is_an_entry_whenever_its_card_shows(monkeypatch):
        monkeypatch.setattr("hub.views.tools_page", lambda request: _all_flags_page())
        entries = tool_entries(RequestFactory().get("/"))
        cards = _all_cards_in_page_order()
        assert [entry.key for entry in entries] == [card.search_key for card in cards]
        assert [entry.target for entry in entries] == [card.target for card in cards]
        by_key = {entry.key: entry for entry in entries}
        assert by_key["tools.guild-settings"].where == "Admin Tools › Ceramics"
        assert by_key["tools.site-settings"].where == "Admin Tools › Webmaster"
        assert by_key["tools.manage-members"].url == f"{reverse('hub_admin_tools')}?show=tools.manage-members"


def _all_cards_in_page_order() -> list[Any]:
    return [card for cards in _all_flags_page().sections.values() for card in cards]


def _settings_viewer(monkeypatch: pytest.MonkeyPatch) -> User:
    """An instructor who is a payee while payouts are on: the viewer every Settings section renders for."""
    monkeypatch.setattr("billing.payouts.payouts_on", lambda: True)
    monkeypatch.setattr("billing.payouts.is_payee", lambda request, member: True)
    MembershipPlanFactory()
    user = User.objects.create_user(username="settings-viewer", password="pass")
    user.member.instructor_slug = "ada"
    user.member.save(update_fields=["instructor_slug"])
    return user


def _index(user: User) -> list[SearchEntry]:
    request = RequestFactory().get("/search/index/")
    request.user = user
    request.view_as = ViewAs(actual=compute_actual_roles(user), picked=None)
    return index_for(request)


@pytest.mark.django_db
def describe_every_settings_section():
    def it_maps_every_settings_heading_to_an_entry(client: Client, monkeypatch: pytest.MonkeyPatch):
        user = _settings_viewer(monkeypatch)
        client.force_login(user)
        html = client.get(reverse("hub_user_settings")).content.decode()
        headings = {
            " ".join(re.sub(r"<[^>]+>", " ", text).split())
            for attrs, text in re.findall(r"<h2([^>]*)>(.*?)</h2>", html, re.S)
            if "pl-modal__title" not in attrs
        }
        assert headings == set(SETTINGS_SECTIONS)
        settings_url = reverse("hub_user_settings")
        rung = {entry.target for entry in _index(user) if entry.url.startswith(settings_url)}
        for heading, key in SETTINGS_SECTIONS.items():
            assert key in rung, f"{heading}: no Settings entry rings {key}"
            assert f'data-guidance-target="{key}"' in html or f'data-help-key="{key}"' in html, heading


#: One card tag on the tools page, attributes and all.
CARD_TAG = re.compile(r'<a class="hub-card pl-tool-card"[^>]*>')


@pytest.mark.django_db
def describe_every_shown_card_carries_its_target():
    def _assert_each_card_carries_one_target(client: Client) -> None:
        response = client.get(reverse("hub_admin_tools"))
        shown = [card for cards in response.context["tool_sections"].values() for card in cards]
        tags = CARD_TAG.findall(response.content.decode())
        assert shown and len(tags) == len(shown)
        assert all(tag.count("data-guidance-target=") == 1 for tag in tags), tags
        carried = [re.search(r'data-guidance-target="([^"]+)"', tag).group(1) for tag in tags]  # type: ignore[union-attr]
        assert sorted(carried) == sorted(card.target for card in shown)

    def it_rings_every_card_an_admin_with_the_webmaster_capability_sees(client: Client):
        MembershipPlanFactory()
        user = User.objects.create_user(username="webmaster", password="pass")
        user.member.fog_role = Member.FogRole.ADMIN
        user.member.save(update_fields=["fog_role"])
        AdminCapability.objects.create(member=user.member, capability=AdminCapability.Capability.WEBMASTER)
        client.force_login(user)
        _assert_each_card_carries_one_target(client)

    def it_rings_every_card_a_guild_lead_who_teaches_sees(client: Client):
        MembershipPlanFactory()
        user = User.objects.create_user(username="lead", password="pass")
        user.member.instructor_slug = "lead"
        user.member.save(update_fields=["instructor_slug"])
        GuildFactory(guild_lead=user.member)
        offering = ClassOfferingFactory()
        offering.instructors.add(user.member)
        client.force_login(user)
        _assert_each_card_carries_one_target(client)
