"""Top bar search in a real browser (#1477): the box, its states, matching, and the ring on arrival.

The box opens from the top bar's magnifier, Ctrl+K, Cmd+K or / (outside a text field) and closes
on Esc. Matching runs in ``static/js/search.js``; ``window.plSearch.match`` is run here against
fixed entries so prefix, typo, word order, synonyms and ranking are pinned without the registry.
Choosing a result lands on the page and tab with ``?show=<target>`` and the control is ringed
by the What's New highlight. Run with ``pytest -m e2e`` on PostgreSQL.
"""

from __future__ import annotations

import re

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from classes.models import ClassSettings
from core.help_registry import HELP_KEYS
from membership.models import Member
from tests.membership.factories import GuildFactory, GuildMembershipFactory, MembershipPlanFactory

BOX = ".pl-search"
POPOVER = ".driver-popover.pl-tour--show"
INPUT = "[data-search-input]"


def _sign_in(page, live_server, login_via_code, email: str) -> Member:
    MembershipPlanFactory()
    login_via_code(email)
    member = Member.objects.get(user=get_user_model().objects.get(username=email))
    member.welcome_dismissed_at = timezone.now()
    member.guided_tours_enabled = False
    member.save(update_fields=["welcome_dismissed_at", "guided_tours_enabled"])
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(f"{live_server.url}{reverse('hub_home')}")
    return member


def _search(page, text: str) -> None:
    page.locator("[data-search-open]").click()
    expect(page.locator(INPUT)).to_be_focused()
    page.locator(INPUT).fill(text)


def describe_the_box():
    def it_opens_from_the_button_ctrl_k_cmd_k_and_slash_and_closes_on_esc(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-keys@example.com")
        box = page.locator(BOX)
        expect(box).to_be_hidden()
        for opener in ("button", "Control+k", "Meta+k", "/"):
            if opener == "button":
                page.locator("[data-search-open]").click()
            else:
                page.locator("body").press(opener)
            expect(box).to_be_visible()
            expect(page.locator(INPUT)).to_be_focused()
            expect(box).to_contain_text("Type what you are looking for")
            page.keyboard.press("Escape")
            expect(box).to_be_hidden()

    def it_lists_the_orientation_features_the_viewer_can_reach_with_where_each_lives(page, live_server, login_via_code):
        member = _sign_in(page, live_server, login_via_code, "search-orient@example.com")
        GuildMembershipFactory(member=member, guild=GuildFactory(name="Wood Guild", is_active=True))
        page.reload()
        _search(page, "orientation")
        guild_tab = page.locator('[data-search-result="guild.orientations"]')
        expect(guild_tab).to_contain_text("Guild Page › Orientations")
        expect(page.locator('[data-search-result="home.orientation-requests"]')).to_contain_text("Home")
        expect(guild_tab.locator("mark")).to_have_text("Orientation")
        # Guild staff features are not this member's to see.
        expect(page.locator('[data-search-result="guild.orientation-settings"]')).to_have_count(0)
        # Arrow keys move the choice.
        first = page.locator("[data-search-result]").first
        expect(first).to_have_attribute("aria-selected", "true")
        page.keyboard.press("ArrowDown")
        expect(first).to_have_attribute("aria-selected", "false")
        expect(page.locator("[data-search-result]").nth(1)).to_have_attribute("aria-selected", "true")

    def it_says_no_matches_and_links_help_search_with_the_words(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-none@example.com")
        _search(page, "zxqv wizard")
        expect(page.locator(BOX)).to_contain_text("No matches for “zxqv wizard”.")
        link = page.locator(f"{BOX} a.pl-btn")
        expect(link).to_have_attribute("href", f"{reverse('hub_help_search')}?q=zxqv%20wizard")

    def it_says_search_is_unavailable_when_the_index_fails_to_load(page, live_server, login_via_code, monkeypatch):
        def broken(request):
            raise RuntimeError("index down")

        monkeypatch.setattr("hub.search_views.index_for", broken)
        _sign_in(page, live_server, login_via_code, "search-down@example.com")
        page.locator("[data-search-open]").click()
        expect(page.locator(BOX)).to_contain_text("Search is unavailable right now. Try again.")
        expect(page.locator("[data-search-retry]")).to_be_visible()

    def it_fills_the_top_of_a_390_wide_phone(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-phone@example.com")
        page.set_viewport_size({"width": 390, "height": 844})
        page.reload()
        _search(page, "door")
        result = page.locator('[data-search-result="home.door-code"]')
        expect(result).to_be_visible()
        box = page.locator(BOX).bounding_box()
        assert box is not None and box["x"] <= 1 and box["width"] >= 388, box
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        result.click()
        expect(page).to_have_url(re.compile(re.escape(reverse("hub_home")) + r"$"))


FIXED = [
    {
        "key": "a.notify",
        "title": "Notification Settings",
        "where": "Settings",
        "what": "Emails and push.",
        "keywords": ["unsubscribe", "stop emails"],
        "text": "",
        "url": "/a/",
    },
    {
        "key": "a.door",
        "title": "Door Code",
        "where": "Home",
        "what": "The front door.",
        "keywords": [],
        "text": "",
        "url": "/b/",
    },
    {
        "key": "a.orient",
        "title": "Orientations",
        "where": "Guild Page",
        "what": "Book one.",
        "keywords": ["training"],
        "text": "",
        "url": "/c/",
    },
    {
        "key": "a.steps",
        "title": "Calendar",
        "where": "Calendar",
        "what": "Events.",
        "keywords": [],
        "text": "Orientations show here too.",
        "url": "/d/",
    },
]


def _match(page, text: str) -> list[list[str]]:
    return page.evaluate(
        "([entries, text]) => window.plSearch.match(entries, text).map(r => [r.entry.key, r.because])", [FIXED, text]
    )


def describe_matching():
    def it_finds_partial_words_typos_any_order_and_synonyms_and_ranks_the_name_first(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-match@example.com")
        page.wait_for_function("window.plSearch && window.plSearch.match")
        # A partial word, and the name above a mention in another entry's steps.
        assert _match(page, "orient") == [["a.orient", ""], ["a.steps", ""]]
        # One letter missing, changed or swapped in a word of 5 letters or more.
        for typo in ("orientaion", "orientetion", "oreintation"):
            assert _match(page, typo)[0] == ["a.orient", ""], typo
        # A one letter typo in a short word is not a match.
        assert _match(page, "doer") == []
        # Any order.
        assert _match(page, "code door") == [["a.door", ""]]
        # Synonyms, with the keyword that matched.
        assert _match(page, "stop emails") == [["a.notify", "stop emails"]]
        assert _match(page, "unsubscribe") == [["a.notify", "unsubscribe"]]
        assert _match(page, "training") == [["a.orient", "training"]]
        # Every word must match.
        assert _match(page, "door wizard") == []
        assert _match(page, "  ") == []


def describe_arrival():
    def it_lands_on_the_settings_tab_and_rings_the_setting(page, live_server, login_via_code, monkeypatch):
        # No What's New entry names the control, so the ring is search's own: the feature's title.
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        _sign_in(page, live_server, login_via_code, "search-arrive@example.com")
        _search(page, "profile")
        expect(page.locator('[data-search-result="account.profile"]')).to_be_visible()
        page.keyboard.press("Enter")
        expect(page.locator(POPOVER)).to_be_visible()
        expect(page.locator(f"{POPOVER} .driver-popover-title")).to_have_text("Your Profile")
        control = page.locator('[data-guidance-target="account.name-shown"]')
        expect(control).to_have_class(re.compile(r"\bdriver-active-element\b"))
        expect(control).to_be_in_viewport()
        assert f"{reverse('hub_user_settings')}?tab=profile" in page.url

    def it_lands_on_a_guild_settings_tab_and_rings_the_control(page, live_server, login_via_code):
        member = _sign_in(page, live_server, login_via_code, "search-lead@example.com")
        guild = GuildFactory(name="Lead Guild", is_active=True, guild_lead=member)
        page.reload()
        _search(page, "send a poll")
        page.locator('[data-search-result="guild.email-polls"]').click()
        expect(page.locator(POPOVER)).to_be_visible()
        control = page.locator('[data-guidance-target="guild.email-polls"]')
        expect(control).to_have_class(re.compile(r"\bdriver-active-element\b"))
        assert f"{reverse('hub_guild_edit', kwargs={'pk': guild.pk})}?tab=announcements" in page.url

    def it_lands_on_a_help_keys_page_and_tab_and_rings_its_control(page, live_server, login_via_code, monkeypatch):
        # Part 2: a help key is an entry of its own, ringing the control stamped data-help-key.
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        _sign_in(page, live_server, login_via_code, "search-help@example.com")
        _search(page, "skills")
        page.locator('[data-search-result="settings.skills"]').click()
        expect(page.locator(POPOVER)).to_be_visible()
        expect(page.locator(f"{POPOVER} .driver-popover-title")).to_have_text(HELP_KEYS["settings.skills"]["title"])
        control = page.locator('[data-help-key="settings.skills"]')
        expect(control).to_have_class(re.compile(r"\bdriver-active-element\b"))
        assert f"{reverse('hub_user_settings')}?tab=profile" in page.url

    def it_lands_on_admin_tools_and_rings_the_card(page, live_server, login_via_code, monkeypatch):
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        member = _sign_in(page, live_server, login_via_code, "search-admin@example.com")
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
        page.reload()
        _search(page, "invite members")
        page.locator('[data-search-result="tools.manage-members"]').click()
        expect(page.locator(POPOVER)).to_be_visible()
        control = page.locator('[data-guidance-target="tools.manage-members"]')
        expect(control).to_have_class(re.compile(r"\bdriver-active-element\b"))
        assert reverse("hub_admin_tools") in page.url

    def it_lands_on_a_switchs_portal_page_and_rings_its_row(page, live_server, login_via_code, monkeypatch):
        # Part 3: a settings switch opens the portal page that edits it, and the row around its field is ringed.
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        _admin(_sign_in(page, live_server, login_via_code, "search-switch@example.com"))
        page.reload()
        _search(page, "help page")
        page.locator('[data-search-result="siteconfiguration.help-page-enabled"]').click()
        expect(page.locator(POPOVER)).to_be_visible()
        row = page.locator('[data-guidance-target="siteconfiguration.help-page-enabled"]')
        expect(row).to_have_class(re.compile(r"\bdriver-active-element\b"))
        expect(row.locator("#id_help_page_enabled")).to_have_count(1)
        expect(row).to_be_in_viewport()
        assert reverse("hub_admin_features") in page.url

    def it_lands_on_a_django_admin_change_page_and_rings_the_field(page, live_server, login_via_code, monkeypatch):
        # A setting only the Django admin edits opens its change page, ringed by the same highlight.
        monkeypatch.setattr("plfog.version.CHANGELOG", [])
        settings = ClassSettings.load()
        _admin(_sign_in(page, live_server, login_via_code, "search-django-admin@example.com"))
        page.reload()
        _search(page, "waitlist claim")
        page.locator('[data-search-result="classsettings.waitlist-claim-window-hours"]').click()
        expect(page.locator(POPOVER)).to_be_visible()
        expect(page.locator(f"{POPOVER} .driver-popover-title")).to_have_text("Waitlist claim window hours")
        row = page.locator('[data-guidance-target="classsettings.waitlist-claim-window-hours"]')
        expect(row).to_have_class(re.compile(r"\bdriver-active-element\b"))
        expect(row.locator("#id_waitlist_claim_window_hours")).to_have_count(1)
        assert reverse("admin:classes_classsettings_change", args=[settings.pk]) in page.url


def _admin(member: Member) -> None:
    """Make the signed in member an admin, who is a Django superuser as every sign in makes them."""
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()


#: Records, after every handler has run, whether anything cancelled the last keydown.
_WATCH_KEYS = "window.addEventListener('keydown', (e) => { window.__plLastPrevented = e.defaultPrevented; })"


def describe_keys_inside_a_field():
    """`/` and Ctrl+K belong to the field they are typed in (#1477 fix round 1)."""

    def it_leaves_slash_and_ctrl_k_to_an_input_and_a_textarea(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-fields@example.com")
        page.goto(f"{live_server.url}{reverse('hub_beta_feedback')}")
        page.evaluate(_WATCH_KEYS)
        for field in ("#id_subject", "#id_message"):
            box = page.locator(field)
            box.click()
            page.keyboard.type("a/b")
            expect(box).to_have_value("a/b")
            for combo in ("Control+k", "Meta+k"):
                page.keyboard.press(combo)
                assert page.evaluate("window.__plLastPrevented") is False, (field, combo)
            expect(page.locator(BOX)).to_be_hidden()

    def it_leaves_slash_and_ctrl_k_to_a_quill_editor(page, live_server, login_via_code):
        from tests.e2e.boosted_navigation_spec import WIKI_EMAIL, _seed_admin_with_a_wiki_page

        wiki_page = _seed_admin_with_a_wiki_page()
        login_via_code(WIKI_EMAIL)
        page.set_viewport_size({"width": 1280, "height": 900})
        page.goto(f"{live_server.url}{reverse('hub_wiki_edit', args=[wiki_page.slug])}")
        editor = page.locator(".ql-editor").first
        expect(editor).to_be_visible()
        editor.click()
        page.keyboard.type("cut/fold")
        expect(editor).to_contain_text("cut/fold")
        page.keyboard.press("Control+k")
        expect(page.locator(BOX)).to_be_hidden()

    def it_does_nothing_on_ctrl_k_in_its_own_box(page, live_server, login_via_code):
        _sign_in(page, live_server, login_via_code, "search-own@example.com")
        page.evaluate(_WATCH_KEYS)
        _search(page, "door")
        page.keyboard.press("Control+k")
        expect(page.locator(BOX)).to_be_visible()
        expect(page.locator(INPUT)).to_have_value("door")
        assert page.evaluate("window.__plLastPrevented") is True
