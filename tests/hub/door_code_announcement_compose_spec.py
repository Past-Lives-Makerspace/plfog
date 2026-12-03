"""The door code announcement in the composer (#1416): previewed, saved and sent with its code box.

The code is set by the app alone, so the composer posts none: the preview takes it from the
saved draft named by ``draft_pk``, a save over the draft keeps it, and the send emails the box.
The repo is public: every code here is an obviously fake value.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from membership.models import AnnouncementDraft, Member, announcement_code_box_html
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

FAKE_CODE = "4242#"
BOX = "data-announcement-code"


def _door_code_draft(client: Client) -> AnnouncementDraft:
    """Sign in an admin and save a new door code, which drafts its announcement."""
    User.objects.create_superuser(username="dooradmin", email="dooradmin@example.com", password="p")
    client.login(username="dooradmin", password="p")
    client.post(reverse("hub_admin_door_code"), {"door_code": FAKE_CODE})
    return AnnouncementDraft.objects.get()


def _composer_post(draft: AnnouncementDraft, **overrides: str) -> dict[str, str]:
    """What the composer posts for the resumed door code draft: its fields, and never a code."""
    data = {
        "audience": "site",
        "subject": draft.written_subject,
        "body": draft.body,
        "send_email": "on",
        "push_enabled": "on",
        "mark_as_urgent": "on",
        "include_never_logged_in": "on",
        "discord_channel": "none",
        "mention": "none",
        "draft_pk": str(draft.pk),
    }
    data.update(overrides)
    return data


def describe_the_composer_preview():
    def it_shows_the_code_box_of_the_draft_it_previews(client: Client):
        draft = _door_code_draft(client)
        content = client.post(reverse("hub_compose_preview"), _composer_post(draft)).content.decode()
        assert BOX in content

    def it_shows_the_same_box_the_send_emails(client: Client):
        draft = _door_code_draft(client)
        content = client.post(reverse("hub_compose_preview"), _composer_post(draft)).content.decode()
        # The preview autoescapes the whole email into the iframe's srcdoc.
        assert escape(announcement_code_box_html(FAKE_CODE)) in content

    def it_shows_no_box_for_a_compose_with_no_saved_draft(client: Client):
        _door_code_draft(client)
        content = client.post(reverse("hub_compose_preview"), _composer_post(AnnouncementDraft(), draft_pk="")).content
        assert BOX.encode() not in content


def describe_saving_and_sending_from_the_composer():
    def it_keeps_the_code_when_the_draft_is_edited_and_saved(client: Client):
        draft = _door_code_draft(client)
        response = client.post(
            reverse("hub_compose_save_draft"), _composer_post(draft, body="<p>Edited. New code 4242#.</p>")
        )
        assert response.status_code == 200
        draft.refresh_from_db()
        assert draft.body == "<p>Edited. New code 4242#.</p>"
        assert draft.code == FAKE_CODE
        assert draft.title == "Urgent: New Door Code Changed"

    def it_emails_the_code_box_when_sent(client: Client, mailoutbox):
        MembershipPlanFactory()
        reader = User.objects.create_user(username="reader", email="reader@example.com", last_login=timezone.now())
        reader.member.status = Member.Status.ACTIVE
        reader.member.save(update_fields=["status"])
        draft = _door_code_draft(client)
        client.post(reverse("hub_compose_save_draft"), _composer_post(draft))

        client.post(reverse("hub_compose_send"), _composer_post(draft))
        call_command("send_queued_announcements")

        draft.refresh_from_db()
        assert draft.sent_at is not None
        [email] = [m for m in mailoutbox if "reader@example.com" in m.to]
        html = email.alternatives[0][0]
        assert html.count(BOX) == 1
        assert html.index(BOX) < html.index("The door code changed.")
        assert "4242#" in email.body
