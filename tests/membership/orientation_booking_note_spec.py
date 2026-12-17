"""BDD specs for the orientation booking note in the confirmation email (#413).

An orienter sets a rich text note on an orientation type; a member whose booking of that
type is confirmed gets it in both parts of the confirmation email, between the details
block and the calendar line. A type with no note sends today's email byte for byte: the
golden files under ``fixtures/orientation_confirmed_golden`` were rendered from the
templates as they stood before the note existed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from django.core import mail
from django.template.loader import render_to_string
from django.test import override_settings

from membership import orientations
from membership.models import OrientationBooking
from tests.membership.factories import (
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

GOLDEN = Path(__file__).parent / "fixtures" / "orientation_confirmed_golden"
CALENDAR_LINE = "We've attached an updated calendar invite."


def _fixed_context(kind: str) -> dict[str, Any]:
    """A fixed context for the golden renders: ``full`` takes every optional branch, ``bare`` none."""
    full = kind == "full"
    slot = SimpleNamespace(
        orienter=object() if full else None,
        orienter_first_name="Ada",
        starts_at=datetime(2026, 12, 5, 18, 30, tzinfo=UTC),
        with_label="with Ada" if full else "",
        location="Wood Shop" if full else "",
    )
    return {
        "booking": SimpleNamespace(hold_state="captured" if full else "none", amount_paid_cents=2500),
        "slot": slot,
        "orientation_type": SimpleNamespace(name="Shop Basics", booking_note="") if full else None,
        "greeting_name": "Maya",
        "owner_name": "Wood Guild",
        "owner_url": "https://example.com/guilds/wood/",
        "owner_page_label": "guild page",
        "cancel_url": "https://example.com/cancel/abc/",
        "change_url": "https://example.com/guilds/wood/?tab=orientations&type=1&change=2#guild-orientation",
        "cancellation_policy": "Cancel 24 hours ahead or pay a $10 late fee." if full else "",
    }


def _render(kind: str, extension: str) -> str:
    return render_to_string(f"membership/emails/orientation_confirmed.{extension}", _fixed_context(kind))


def _confirm_with_note(note: str) -> tuple[str, str]:
    """Confirm a booking of a type carrying ``note``; return the member email's text and html parts."""
    orientation_type = OrientationTypeFactory(name="Shop Basics", booking_note=note)
    slot = OrientationSlotFactory(guild=orientation_type.guild, orientation_type=orientation_type)
    booking = OrientationBookingFactory(slot=slot, status=OrientationBooking.Status.REQUESTED)
    mail.outbox.clear()
    orientations.confirm_orientation(booking)
    sent = next(m for m in mail.outbox if m.to == [booking.member.primary_email])
    html = next(content for content, mimetype in sent.alternatives if mimetype == "text/html")
    return sent.body, html


def describe_a_type_with_no_booking_note():
    # The footer reads MEMBER_BASE_URL from the environment; pin the value the golden files carry.
    @override_settings(MEMBER_BASE_URL="https://members.pastlives.space")
    @pytest.mark.parametrize("kind", ["full", "bare"])
    @pytest.mark.parametrize("extension", ["txt", "html"])
    def it_sends_todays_confirmation_email_byte_for_byte(kind: str, extension: str):
        assert _render(kind, extension) == (GOLDEN / f"{kind}.{extension}").read_text()

    def it_adds_no_note_block_to_a_real_confirmation():
        text, html = _confirm_with_note("")
        assert "data-booking-note" not in html
        assert "Shop Basics" in text


def describe_a_type_with_a_booking_note():
    def it_carries_the_note_in_both_parts_between_the_details_and_the_calendar_line():
        text, html = _confirm_with_note("<p>Bring <strong>closed-toe shoes</strong>.</p>")
        assert "Bring closed-toe shoes." in text
        assert text.index("When:") < text.index("Bring closed-toe shoes.") < text.index(CALENDAR_LINE)
        assert "<strong" in html and "closed-toe shoes</strong>" in html
        assert html.index("When</span>") < html.index("data-booking-note") < html.index(CALENDAR_LINE)

    def it_keeps_a_working_external_link():
        url = "https://forms.example.com/wood-intake"
        text, html = _confirm_with_note(f'<p>Fill out <a href="{url}">the intake form</a> first.</p>')
        assert f'href="{url}"' in html
        # The shared text fallback (rich_email_text) keeps a link's words, not its URL.
        assert "Fill out the intake form first." in text

    def it_never_delivers_hostile_markup_stored_on_the_type():
        text, html = _confirm_with_note('<p>Hi<script>alert(1)</script><img src=x onerror="alert(2)"></p>')
        assert "<script" not in html and "onerror" not in html
        assert "<script" not in text
        assert "Hi" in text
