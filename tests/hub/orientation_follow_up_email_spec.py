"""BDD specs for an orientation's follow-up email fields and Mark Oriented sending it (#1813).

The guild Orientations card, its cloned blank row, the Add an Orientation page and the
equipment orientation row carry "Follow-up email subject" and a Quill "Follow-up email
message" under the booking note; the save sanitizes the message with ``clean_rich_html``.
Mark Oriented on the Bookings tab sends the same follow-up the nightly sweep sends, once.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from hub.forms import OrientationTypeForm
from membership import orientations
from membership.models import Guild, Member, OrientationBooking, OrientationType
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

SUBJECT = "Your drum kit next steps"
MESSAGE = '<p>Book the drum room <a href="https://forms.example.com/drums">here</a>.</p>'


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _types_data(rows: list[dict[str, Any]], initial: int) -> dict[str, Any]:
    data: dict[str, Any] = {
        "otypes-TOTAL_FORMS": str(len(rows)),
        "otypes-INITIAL_FORMS": str(initial),
        "otypes-MIN_NUM_FORMS": "0",
        "otypes-MAX_NUM_FORMS": "1000",
    }
    for index, row in enumerate(rows):
        values = {
            "name": "Drums",
            "description": "",
            "booking_note": "",
            "thankyou_subject": "",
            "thankyou_body": "",
            "duration_minutes": "60",
            "price": "",
            "default_seats": "4",
            "default_location": "",
            "sort_order": "0",
            "is_active": "on",
            **row,
        }
        for field, value in values.items():
            data[f"otypes-{index}-{field}"] = value
    return data


def _led_guild(client: Client, username: str) -> Guild:
    return GuildFactory(name="Music Guild", guild_lead=_login(client, username))


def _fields_follow_the_note(content: str, prefix: str) -> bool:
    note = content.index(f'name="{prefix}-booking_note"')
    subject = content.index(f'name="{prefix}-thankyou_subject"')
    message = content.index(f'name="{prefix}-thankyou_body"')
    return note < subject < message


def describe_the_form():
    def it_strips_a_script_tag_from_the_message_and_keeps_the_words():
        form = OrientationTypeForm(data={"thankyou_body": "<p>Next steps.</p><script>alert(1)</script>"})
        form.is_valid()
        assert form.cleaned_data["thankyou_body"] == "<p>Next steps.</p>"

    def it_stores_a_blank_message_as_blank():
        form = OrientationTypeForm(data={"thankyou_body": ""})
        form.is_valid()
        assert form.cleaned_data["thankyou_body"] == ""

    def it_labels_the_fields_and_says_blank_uses_the_guilds_thankyou():
        form = OrientationTypeForm()
        assert form.fields["thankyou_subject"].label == "Follow-up email subject"
        assert form.fields["thankyou_body"].label == "Follow-up email message"
        for name in ("thankyou_subject", "thankyou_body"):
            assert "Blank uses the guild's Thank-you Email." in form.fields[name].help_text


def describe_the_guild_editor():
    def it_shows_both_fields_under_the_booking_note_on_a_card_and_the_blank_row(client: Client):
        guild = _led_guild(client, "fu_guild_render")
        OrientationTypeFactory(guild=guild, name="Drums", thankyou_subject=SUBJECT)
        content = client.get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert _fields_follow_the_note(content, "otypes-0")
        assert _fields_follow_the_note(content, "otypes-__prefix__")
        assert "Follow-up email subject" in content
        assert "Follow-up email message" in content
        assert f'value="{SUBJECT}"' in content

    def it_saves_both_fields_and_sanitizes_the_message(client: Client):
        guild = _led_guild(client, "fu_guild_save")
        orientation_type = OrientationTypeFactory(guild=guild, name="Drums")
        url = reverse("hub_guild_orientation_types_save", args=[guild.pk])
        row = {
            "id": str(orientation_type.pk),
            "thankyou_subject": SUBJECT,
            "thankyou_body": MESSAGE + "<script>alert(1)</script>",
        }
        response = client.post(url, _types_data([row], initial=1))
        assert response.status_code == 302
        orientation_type.refresh_from_db()
        assert orientation_type.thankyou_subject == SUBJECT
        assert "<script" not in orientation_type.thankyou_body
        assert 'href="https://forms.example.com/drums"' in orientation_type.thankyou_body

    def it_shows_the_fields_on_the_add_an_orientation_page(client: Client):
        member = _login(client, "fu_add_page", fog_role=Member.FogRole.ADMIN)
        GuildFactory(name="Music Guild", guild_lead=member)
        content = client.get(reverse("hub_orientation_add")).content.decode()
        assert 'name="thankyou_subject"' in content
        assert 'name="thankyou_body"' in content


def describe_the_equipment_editor():
    def _managed(client: Client, username: str) -> tuple[Any, OrientationType]:
        laser = EquipmentFactory(name="Laser Engraver")
        EquipmentStaffMembershipFactory(equipment=laser, member=_login(client, username))
        orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=laser, name="Laser Basics")
        return laser, orientation_type

    def it_shows_both_fields_under_the_booking_note(client: Client):
        laser, _orientation_type = _managed(client, "fu_equip_render")
        content = client.get(reverse("hub_equipment_manage", args=[laser.slug]), {"tab": "orientation"}).content
        assert _fields_follow_the_note(content.decode(), "otypes-0")
        assert _fields_follow_the_note(content.decode(), "otypes-__prefix__")

    def it_saves_both_fields(client: Client):
        laser, orientation_type = _managed(client, "fu_equip_save")
        url = reverse("hub_equipment_orientation_types_save", args=[laser.slug])
        row = {
            "id": str(orientation_type.pk),
            "name": "Laser Basics",
            "thankyou_subject": SUBJECT,
            "thankyou_body": MESSAGE,
        }
        assert client.post(url, _types_data([row], initial=1)).status_code == 302
        orientation_type.refresh_from_db()
        assert orientation_type.thankyou_subject == SUBJECT
        assert "the drum room" in orientation_type.thankyou_body


def describe_mark_oriented():
    def _booking() -> OrientationBooking:
        otype = OrientationTypeFactory(guild=GuildFactory(name="Music Guild"), name="Drums", thankyou_subject=SUBJECT)
        starts = timezone.now() - timedelta(hours=3)
        slot = OrientationSlotFactory(
            guild=otype.guild, orientation_type=otype, starts_at=starts, ends_at=starts + timedelta(hours=1)
        )
        booking = OrientationBookingFactory(slot=slot)
        booking.confirm()
        mail.outbox.clear()
        return booking

    def it_sends_the_follow_up_email_once(client: Client):
        _login(client, "fu_mark_once", fog_role=Member.FogRole.ADMIN)
        booking = _booking()
        with patch("core.events.discord.post_embed", return_value=True) as mock_post:
            client.post(reverse("hub_orientation_toggle_completed", args=[booking.pk]), {"completed": "1"})
        assert [m.subject for m in mail.outbox] == [SUBJECT]
        assert mail.outbox[0].to == [booking.member.primary_email]
        assert not mock_post.called

    def it_sends_one_in_total_through_undo_mark_again_and_the_sweep(client: Client):
        _login(client, "fu_mark_again", fog_role=Member.FogRole.ADMIN)
        booking = _booking()
        url = reverse("hub_orientation_toggle_completed", args=[booking.pk])
        with patch("core.events.discord.post_embed", return_value=True):
            client.post(url, {"completed": "1"})
            client.post(url, {"completed": "0"})
            client.post(url, {"completed": "1"})
            assert orientations.auto_complete() == 0
        booking.refresh_from_db()
        assert booking.is_completed is True
        assert [m.subject for m in mail.outbox] == [SUBJECT]

    def it_sends_nothing_when_the_mark_is_refused(client: Client):
        _login(client, "fu_mark_hold", fog_role=Member.FogRole.ADMIN)
        booking = _booking()
        OrientationBooking.objects.filter(pk=booking.pk).update(authorized_cents=1500, amount_paid_cents=0)
        client.post(reverse("hub_orientation_toggle_completed", args=[booking.pk]), {"completed": "1"})
        assert mail.outbox == []
