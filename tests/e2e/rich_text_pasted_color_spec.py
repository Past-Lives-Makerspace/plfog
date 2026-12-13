"""End-to-end (#1674, feedback request #71): text pasted into a rich text editor reads in the theme's color.

Text copied out of Google Docs carries ``style="color: rgb(0, 0, 0)"`` on every span. Quill
used to keep that color, so the pasted text showed black on the dark theme's background until
the save's sanitizer stripped it, and the class composer's browser draft brought it back after
a reload. ``static/js/rich-editor-init.js`` now leaves color, background, font and size out of
every editor's formats. All of it lives in the browser, which no Django spec can see.
Screenshots of the class composer description go to ``PL_SCREENSHOT_DIR`` when it is set.
Run with ``pytest -m e2e``.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import cast

import pytest
from django.contrib.auth import get_user_model
from django.urls import reverse
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import expect

from classes.factories import CategoryFactory, InstructorFactory, UserFactory
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

TEACHER_EMAIL = "pasted-color-teacher@example.com"
ADMIN_EMAIL = "pasted-color-admin@example.com"
DESCRIPTION = '.pl-rte[data-rte-for="id_description"]'
DESCRIPTION_EDITOR = f"{DESCRIPTION} .ql-editor"
# What Google Docs puts on the clipboard: every run of text wrapped in a span that names its
# color, font and size, a highlight on one word, and real bold that should still come through.
GOOGLE_DOCS_HTML = (
    '<p><span style="color: rgb(0, 0, 0); font-family: Arial; font-size: 11pt;">Two evenings at the </span>'
    '<span style="color: rgb(0, 0, 0); background-color: rgb(255, 255, 0);">forge</span>'
    '<b style="color: rgb(0, 0, 0);">, cold anvil to finished hook.</b></p>'
)
PASTED_TEXT = "Two evenings at the forge, cold anvil to finished hook."
BLACK = "rgb(0, 0, 0)"


@pytest.fixture(autouse=True)
def _settle_before_the_database_is_truncated(page, live_server, transactional_db):
    """Let the browser go quiet before teardown truncates the tables (see class_composer_draft_spec.py)."""
    yield
    try:
        page.wait_for_load_state("networkidle", timeout=15_000)
    except PlaywrightError:
        pass


def _seed_instructor() -> Member:
    MembershipPlanFactory()
    user = UserFactory(username=TEACHER_EMAIL)
    return cast(Member, InstructorFactory(user=user, full_legal_name="Paste Teacher", instructor_slug="paste-teacher"))


def _open_class_composer(page, live_server, login_via_code) -> None:
    _seed_instructor()
    CategoryFactory()
    login_via_code(TEACHER_EMAIL)
    page.goto(f"{live_server.url}{reverse('classes:teach_class_create')}")
    expect(page.locator(DESCRIPTION_EDITOR)).to_be_visible()


def _dark(page) -> None:
    page.evaluate("document.documentElement.setAttribute('data-theme', 'dark')")


def _paste(page, editor: str, html: str) -> None:
    page.locator(editor).click()
    page.evaluate(
        """([selector, html]) => {
            const data = new DataTransfer();
            data.setData('text/html', html);
            data.setData('text/plain', 'pasted');
            document.querySelector(selector).dispatchEvent(
                new ClipboardEvent('paste', { clipboardData: data, bubbles: true, cancelable: true })
            );
        }""",
        [editor, html],
    )


def _text_colors(page, editor: str) -> tuple[str, list[str]]:
    """The editor's own text color, and the computed color of every run of text inside it."""
    return page.eval_on_selector(
        editor,
        """(root) => {
            const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
            const colors = [];
            while (walker.nextNode()) {
                if (walker.currentNode.textContent.trim()) colors.push(getComputedStyle(walker.currentNode.parentElement).color);
            }
            return [getComputedStyle(root).color, colors];
        }""",
    )


def _expect_readable(page, editor: str) -> None:
    theme_color, colors = _text_colors(page, editor)
    assert theme_color != BLACK
    assert colors
    assert set(colors) == {theme_color}
    expect(page.locator(f"{editor} [style]")).to_have_count(0)


def _screenshot(page, name: str) -> None:
    folder = os.environ.get("PL_SCREENSHOT_DIR")
    if folder:
        page.locator(f".pl-rte-wrap:has({DESCRIPTION})").screenshot(path=str(Path(folder) / f"1674-{name}-dark.png"))


def describe_the_class_composer_description():
    def it_shows_text_pasted_from_google_docs_in_the_dark_themes_color(page, live_server, login_via_code):
        _open_class_composer(page, live_server, login_via_code)
        _dark(page)
        _paste(page, DESCRIPTION_EDITOR, GOOGLE_DOCS_HTML)

        expect(page.locator(DESCRIPTION_EDITOR)).to_have_text(PASTED_TEXT)
        _screenshot(page, "class-description-paste")
        _expect_readable(page, DESCRIPTION_EDITOR)
        # Formatting the toolbar offers still comes through.
        expect(page.locator(f"{DESCRIPTION_EDITOR} strong")).to_have_text(", cold anvil to finished hook.")
        assert "style=" not in page.locator("#id_description").input_value()

    def it_shows_a_restored_draft_holding_old_colored_text_readably(page, live_server, login_via_code):
        _open_class_composer(page, live_server, login_via_code)
        key = page.locator(".pl-composer[data-composer-draft-key]").get_attribute("data-composer-draft-key")
        # A copy kept before this fix: the textarea then held the pasted spans as they were.
        page.evaluate(
            "([key, html]) => window.localStorage.setItem(key, JSON.stringify({ v: 1, at: Date.now(), values: { description: html } }))",
            [key, GOOGLE_DOCS_HTML],
        )
        page.reload()
        _dark(page)
        page.locator("[data-composer-draft-restore]").click()

        expect(page.locator(DESCRIPTION_EDITOR)).to_have_text(PASTED_TEXT)
        _screenshot(page, "class-description-restored")
        _expect_readable(page, DESCRIPTION_EDITOR)


def describe_the_teaching_page_settings():
    def it_drops_pasted_color_from_a_page_editor_and_keeps_its_formatting(page, live_server, login_via_code):
        MembershipPlanFactory()
        login_via_code(ADMIN_EMAIL)
        member = get_user_model().objects.get(username=ADMIN_EMAIL).member
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
        member.sync_user_permissions()
        page.goto(f"{live_server.url}{reverse('classes:admin_teaching_page_settings')}")
        editor = '.pl-rte[data-rte-toolbar="page"][data-rte-for="id_teach_page_how_it_works"] .ql-editor'
        expect(page.locator(editor)).to_be_visible()
        _dark(page)

        page.locator(editor).click()
        page.keyboard.press("Control+a")
        page.keyboard.press("Delete")
        _paste(page, editor, GOOGLE_DOCS_HTML)

        expect(page.locator(editor)).to_have_text(PASTED_TEXT)
        _expect_readable(page, editor)
        expect(page.locator(f"{editor} strong")).to_have_text(", cold anvil to finished hook.")
