"""BDD specs for the Booking note field on the orientation type editors (#413).

The guild Orientation Types card, its cloned blank row, the Add an Orientation page and the
equipment orientation row all carry a Quill "Booking note" under Description; the save
sanitizes it with ``clean_rich_html``, the class welcome email's path.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from hub.forms import OrientationTypeForm
from membership.models import Guild, Member, OrientationType
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    MembershipPlanFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

FORM_LINK = '<p>Fill out <a href="https://forms.example.com/intake">the intake form</a>.</p>'


def _login(client: Client, username: str) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.status = Member.Status.ACTIVE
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
            "name": "Shop Basics",
            "description": "",
            "booking_note": "",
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
    return GuildFactory(name="Wood Guild", guild_lead=_login(client, username))


def _note_follows_description(content: str, prefix: str) -> bool:
    description = content.index(f'name="{prefix}-description"')
    note = content.index(f'name="{prefix}-booking_note"')
    return description < note


def describe_the_form():
    def it_strips_a_script_tag_and_keeps_the_words():
        form = OrientationTypeForm(data={"booking_note": "<p>Bring shoes.</p><script>alert(1)</script>"})
        form.is_valid()
        assert form.cleaned_data["booking_note"] == "<p>Bring shoes.</p>"

    def it_keeps_a_working_external_link():
        form = OrientationTypeForm(data={"booking_note": FORM_LINK})
        form.is_valid()
        assert 'href="https://forms.example.com/intake"' in form.cleaned_data["booking_note"]

    def it_stores_a_blank_note_as_blank():
        form = OrientationTypeForm(data={"booking_note": ""})
        form.is_valid()
        assert form.cleaned_data["booking_note"] == ""


def describe_the_guild_editor():
    def it_shows_the_booking_note_under_description_on_a_card_and_the_blank_row(client: Client):
        guild = _led_guild(client, "note_guild_render")
        OrientationTypeFactory(guild=guild, name="Shop Basics", booking_note=FORM_LINK)
        content = client.get(reverse("hub_guild_orientations", args=[guild.pk])).content.decode()
        assert _note_follows_description(content, "otypes-0")
        assert _note_follows_description(content, "otypes-__prefix__")
        assert "Booking note" in content
        assert "intake form" in content

    def it_saves_a_sanitized_note(client: Client):
        guild = _led_guild(client, "note_guild_save")
        orientation_type = OrientationTypeFactory(guild=guild, name="Shop Basics")
        url = reverse("hub_guild_orientation_types_save", args=[guild.pk])
        note = FORM_LINK + "<script>alert(1)</script>"
        response = client.post(url, _types_data([{"id": str(orientation_type.pk), "booking_note": note}], initial=1))
        assert response.status_code == 302
        orientation_type.refresh_from_db()
        assert "<script" not in orientation_type.booking_note
        assert 'href="https://forms.example.com/intake"' in orientation_type.booking_note

    def it_shows_the_field_on_the_add_an_orientation_page(client: Client):
        member = _login(client, "note_add_page")
        GuildFactory(name="Metal Guild", guild_lead=member)
        member.fog_role = Member.FogRole.ADMIN
        member.save(update_fields=["fog_role"])
        member.sync_user_permissions()
        content = client.get(reverse("hub_orientation_add")).content.decode()
        assert 'name="booking_note"' in content
        assert "rich-editor-init.js" in content


def describe_the_equipment_editor():
    def _managed(client: Client, username: str) -> tuple[Any, OrientationType]:
        laser = EquipmentFactory(name="Laser Engraver")
        EquipmentStaffMembershipFactory(equipment=laser, member=_login(client, username))
        orientation_type = OrientationTypeFactory(
            equipment_owned=True, equipment=laser, name="Laser Basics", booking_note=FORM_LINK
        )
        return laser, orientation_type

    def it_shows_the_booking_note_under_description_with_the_editor_assets(client: Client):
        laser, _orientation_type = _managed(client, "note_equip_render")
        response = client.get(reverse("hub_equipment_manage", args=[laser.slug]), {"tab": "orientation"})
        content = response.content.decode()
        assert _note_follows_description(content, "otypes-0")
        assert _note_follows_description(content, "otypes-__prefix__")
        assert "rich-editor-init.js" in content

    def it_keeps_the_note_through_a_save_of_the_row(client: Client):
        laser, orientation_type = _managed(client, "note_equip_keep")
        url = reverse("hub_equipment_orientation_types_save", args=[laser.slug])
        row = {"id": str(orientation_type.pk), "name": "Laser Basics", "booking_note": FORM_LINK}
        response = client.post(url, _types_data([row], initial=1))
        assert response.status_code == 302
        orientation_type.refresh_from_db()
        assert 'href="https://forms.example.com/intake"' in orientation_type.booking_note
        assert "the intake form</a>" in orientation_type.booking_note
