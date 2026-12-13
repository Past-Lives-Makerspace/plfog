"""BDD specs for an orientation card's description on the guild and equipment pages (#1675).

The cards used to cut the description at 40 words with no way to read the rest before booking.
Now the whole text renders; a long one folds like a guild announcement (about seven lines with
Read More), a short one renders plain. The printed QR sheet keeps its own short cut.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from membership.models import Member, OrientationType
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildOrientationSettingsFactory,
    MembershipPlanFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

# 60 words, numbered so the tail is easy to find, with an author's line break after word 30.
LONG = " ".join(f"w{i}" for i in range(1, 31)) + "\n" + " ".join(f"w{i}" for i in range(31, 61))
SHORT = "Bring closed toe shoes.\nNo prior experience needed."


def _login(client: Client, username: str, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    if not member.full_legal_name:
        member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return user


def _section(content: str, pk: int) -> str:
    """One orientation's markup on a page: from its id to the next one (or the end)."""
    start = content.index(f'id="orientation-type-{pk}"')
    end = content.find('id="orientation-type-', start + 1)
    return content[start : end if end != -1 else len(content)]


def _guild_card(client: Client, username: str, description: str) -> str:
    guild = GuildFactory()
    GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
    orientation_type = OrientationTypeFactory(guild=guild, description=description)
    _login(client, username)
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    return _section(response.content.decode(), orientation_type.pk)


def _equipment_card(client: Client, username: str, description: str) -> tuple[str, str]:
    equipment = EquipmentFactory(name="Fold CNC")
    orientation_type = OrientationTypeFactory(equipment_owned=True, equipment=equipment, description=description)
    _login(client, username)
    response = client.get(reverse("hub_equipment_detail", args=[equipment.slug]))
    assert response.status_code == 200
    content = response.content.decode()
    return content, _section(content, orientation_type.pk)


def _assert_folded_in_full(card: str, pk: int) -> None:
    assert "w60" in card
    assert "…" not in card
    assert "w30<br>w31" in card
    assert "pl-guild-announcement__body--clamp" in card
    assert f'id="orientation-description-{pk}"' in card
    assert f'aria-controls="orientation-description-{pk}"' in card
    assert "x-text=\"open ? 'Show Less' : 'Read More'\"" in card
    assert "data-orientation-more" in card


def _assert_plain(card: str) -> None:
    assert "Bring closed toe shoes.<br>No prior experience needed." in card
    assert "data-orientation-description" in card
    assert "pl-guild-announcement__body--clamp" not in card
    assert "data-orientation-more" not in card


def describe_the_guild_page_card():
    def it_shows_a_long_description_whole_under_the_read_more_fold(client: Client):
        card = _guild_card(client, "fold_guild_long", LONG)
        pk = OrientationType.objects.get().pk
        _assert_folded_in_full(card, pk)

    def it_shows_a_short_description_plain_with_no_toggle(client: Client):
        _assert_plain(_guild_card(client, "fold_guild_short", SHORT))

    def it_escapes_the_description(client: Client):
        card = _guild_card(client, "fold_guild_escape", "<script>alert(1)</script>")
        assert "<script>alert(1)</script>" not in card
        assert "&lt;script&gt;" in card


def describe_the_equipment_page_card():
    def it_shows_a_long_description_whole_under_the_read_more_fold(client: Client):
        content, card = _equipment_card(client, "fold_eq_long", LONG)
        _assert_folded_in_full(card, OrientationType.objects.get().pk)

    def it_loads_the_fold_styles(client: Client):
        content, _ = _equipment_card(client, "fold_eq_css", LONG)
        assert "css/guild-announcements.css" in content

    def it_shows_a_short_description_plain_with_no_toggle(client: Client):
        _, card = _equipment_card(client, "fold_eq_short", SHORT)
        _assert_plain(card)


def describe_the_printed_qr_sheet():
    def it_still_cuts_the_description_short(client: Client):
        guild = GuildFactory()
        GuildOrientationSettingsFactory(guild=guild, is_enabled=True)
        orientation_type = OrientationTypeFactory(guild=guild, description=LONG)
        _login(client, "fold_flyer", fog_role=Member.FogRole.ADMIN)
        response = client.get(reverse("hub_orientation_type_flyer", args=[orientation_type.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert "w32 …" in content
        assert "w33" not in content
