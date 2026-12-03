"""An announcement's code box (#1416): the login code email's gold box above the message.

Covers the branded email HTML (the box above the message, in the login code email's colors and
sizes, the code escaped, and byte for byte unchanged with no code) and the draft's email message
(the box in the HTML, the code as text in the plain part). The repo is public: every code here is
an obviously fake value.
"""

from __future__ import annotations

import pytest

from hub.forms import AnnouncementComposeForm
from membership.models import announcement_code_box_html, build_announcement_email_html
from tests.membership.factories import AnnouncementDraftFactory

pytestmark = pytest.mark.django_db

FAKE_CODE = "4242#"
BOX = "data-announcement-code"


def describe_announcement_code_box_html():
    def it_copies_the_login_code_emails_box():
        box = announcement_code_box_html(FAKE_CODE)
        assert "background-color:#092E4C" in box
        assert "background-color:rgba(238, 180, 75, 0.1)" in box
        assert '<span style="font-size:36px;font-weight:700;letter-spacing:0.3em;color:#EEB44B;">4242#</span>' in box

    def it_escapes_the_code():
        box = announcement_code_box_html("<b>1&2")
        assert "&lt;b&gt;1&amp;2" in box
        assert "<b>" not in box


def describe_build_announcement_email_html():
    def it_puts_the_code_box_above_the_message():
        html = build_announcement_email_html("Urgent: New Door Code Changed", "<p>Zorbly message.</p>", code=FAKE_CODE)
        assert html.count(BOX) == 1
        assert html.index(BOX) < html.index("Zorbly message.")
        assert html.index("Urgent: New Door Code Changed") < html.index(BOX)

    def it_puts_the_code_box_under_the_picture():
        html = build_announcement_email_html(
            "Door", "<p>Zorbly message.</p>", image_url="https://example.com/a.jpg", code=FAKE_CODE
        )
        assert html.index("data-announcement-image") < html.index(BOX) < html.index("Zorbly message.")

    def it_renders_exactly_as_before_without_a_code():
        before = build_announcement_email_html("Call for zine pages", "<p>Send us a page.</p>", sender="Quinn")
        assert (
            build_announcement_email_html("Call for zine pages", "<p>Send us a page.</p>", sender="Quinn", code="")
            == before
        )
        assert BOX not in before


def describe_the_drafts_email_message():
    def it_shows_the_code_box_and_carries_the_code_as_text():
        draft = AnnouncementDraftFactory(
            code=FAKE_CODE, body="<p>The new door code is <strong>4242#</strong>.</p>", mark_as_urgent=True
        )
        message = draft.build_email_message("https://example.com")
        assert message.html_body.count(BOX) == 1
        assert "4242#" in message.body

    def it_shows_no_box_for_an_announcement_without_a_code():
        draft = AnnouncementDraftFactory()
        assert draft.code == ""
        assert BOX not in draft.build_email_message("https://example.com").html_body

    def it_has_no_composer_field():
        assert "code" not in AnnouncementComposeForm.base_fields
