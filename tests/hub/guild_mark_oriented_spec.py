"""BDD specs for Mark Oriented and Remove Orientation on the guild page's Members tab (#1735).

The guild's lead, its staff and admins (the Members tab's gate, view_as aware) mark one or several
followers oriented on one of the guild's types, or its equipment's, at no charge: one silent
OrientationRecord per ticked follower, anyone already oriented on the type skipped and named in the
toast. A row whose orientation came from a hand record can have that record removed, never a booking.
Assertions anchor on markup and factory strings (STANDARDS.md, section 8).
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from membership.models import Member, OrientationBooking, OrientationRecord, OrientationType
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["fog_role", "status"])
    member.sync_user_permissions()
    client.login(username=username, password="pass")
    return member


def _pane(client: Client, guild) -> str:
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    content = response.content.decode()
    return content.split("data-guild-members-pane>", 1)[1].split("data-guild-members-pane", 1)[0]


def _follower(guild, name: str) -> Member:
    member = MemberFactory(preferred_name=name, full_legal_name=f"{name} Testperson")
    GuildMembershipFactory(guild=guild, member=member)
    return member


def _completed_booking(member: Member, orientation_type: OrientationType) -> OrientationBooking:
    slot = OrientationSlotFactory(
        guild=orientation_type.guild,
        orientation_type=orientation_type,
        starts_at=timezone.now() - timedelta(days=3),
        ends_at=timezone.now() - timedelta(days=3) + timedelta(hours=1),
    )
    booking = OrientationBookingFactory(slot=slot, member=member)
    booking.mark_completed()
    return booking


def _mark(client: Client, guild, members: list[Member], orientation_type: OrientationType, **extra: str):
    data = {
        "members": [str(member.pk) for member in members],
        "orientation": str(orientation_type.pk),
        "completed_on": timezone.localdate().isoformat(),
        "note": "",
        **extra,
    }
    return client.post(reverse("hub_guild_mark_oriented", args=[guild.pk]), data)


def _toasts(response) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


def describe_the_modal():
    def it_opens_from_the_header_with_checklist_search_orientation_date_and_note(client: Client):
        lead = _login(client, "mo_modal_lead")
        guild = GuildFactory(guild_lead=lead, name="Gardeners")
        own = OrientationTypeFactory(guild=guild, name="Bed Basics")
        tool = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=guild, name="Tiller"), name="Tiller")
        OrientationTypeFactory(guild=GuildFactory(), name="Elsewhere Type")
        _follower(guild, "Olive")
        pane = _pane(client, guild)
        assert "$dispatch('open-modal', 'guild-mark-oriented')\">+ Mark Oriented</button>" in pane
        assert 'id="guild-mark-oriented-title">Mark Oriented</h2>' in pane
        assert 'placeholder="Search by name" aria-label="Search members"' in pane
        assert f'<option value="{own.pk}">Gardeners — Bed Basics</option>' in pane
        assert f'<option value="{tool.pk}">' in pane
        assert "Elsewhere Type" not in pane
        assert f'name="completed_on" value="{timezone.localdate().isoformat()}"' in pane
        assert 'name="note"' in pane
        assert "data-pl-busy>Mark Oriented</button>" in pane
        assert f'action="{reverse("hub_guild_mark_oriented", args=[guild.pk])}"' in pane

    def it_lists_not_oriented_followers_first_and_leaves_out_the_fully_oriented(client: Client):
        lead = _login(client, "mo_order_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        compost = OrientationTypeFactory(guild=guild, name="Compost Care")
        done = _follower(guild, "Doneperson")
        OrientationRecordFactory(member=done, orientation_type=bed)
        OrientationRecordFactory(member=done, orientation_type=compost)
        partial = _follower(guild, "Partialperson")
        OrientationRecordFactory(member=partial, orientation_type=bed)
        _follower(guild, "Newperson")
        form = _pane(client, guild).split('data-testid="mark-oriented-form"', 1)[1]
        assert form.count('data-testid="mark-oriented-row"') == 2
        assert form.index("Newperson") < form.index("Partialperson")
        assert "Doneperson" not in form
        assert '<span class="pl-mark-oriented__held">Oriented on Bed Basics</span>' in form

    def it_labels_a_retired_type(client: Client):
        lead = _login(client, "mo_retired_lead")
        guild = GuildFactory(guild_lead=lead, name="Retirees")
        OrientationTypeFactory(guild=guild, name="Old Way", is_active=False)
        _follower(guild, "Olive")
        assert "Retirees — Old Way (retired)</option>" in _pane(client, guild)

    def it_says_everyone_is_oriented_when_nobody_is_left_to_mark(client: Client):
        lead = _login(client, "mo_everyone_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        OrientationRecordFactory(member=_follower(guild, "Olive"), orientation_type=bed)
        pane = _pane(client, guild)
        assert "Everyone here is oriented." in pane
        assert 'data-testid="mark-oriented-row"' not in pane
        assert 'data-testid="guild-member-mark-oriented"' not in pane

    def it_offers_nothing_without_a_type_or_a_follower(client: Client):
        lead = _login(client, "mo_none_lead")
        guild = GuildFactory(guild_lead=lead)
        _follower(guild, "Olive")
        pane = _pane(client, guild)
        assert 'data-testid="guild-members-mark-oriented"' not in pane
        assert "guild-mark-oriented" not in pane
        other = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=other)
        assert 'data-testid="guild-members-mark-oriented"' not in _pane(client, other)

    def it_opens_from_a_rows_menu_with_that_member_ticked(client: Client):
        lead = _login(client, "mo_row_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        olive = _follower(guild, "Olive")
        pane = _pane(client, guild)
        assert (
            f"$dispatch('pl-mark-oriented', {{member: '{olive.pk}'}}); $dispatch('open-modal', 'guild-mark-oriented')\""
            ">Mark Oriented</button>"
        ) in pane
        assert "ticked = $event.detail.member ? [$event.detail.member] : []" in pane
        assert f'name="members" value="{olive.pk}" x-model="ticked"' in pane


def describe_marking():
    def it_records_each_ticked_follower_silently_and_free(client: Client):
        lead = _login(client, "mo_save_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        olive, nell = _follower(guild, "Olive"), _follower(guild, "Nell")
        _follower(guild, "Unticked")
        day = timezone.localdate() - timedelta(days=30)
        mail.outbox.clear()
        with mock.patch("core.events.emit.emit") as emit:
            response = _mark(client, guild, [olive, nell], bed, completed_on=day.isoformat(), note="Legacy")
        assert response.status_code == 302
        assert response["Location"] == f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=members"
        assert _toasts(response) == ["2 marked oriented"]
        records = OrientationRecord.objects.filter(orientation_type=bed)
        assert {record.member for record in records} == {olive, nell}
        assert {(record.completed_on, record.note, record.recorded_by) for record in records} == {
            (day, "Legacy", lead.user)
        }
        emit.assert_not_called()
        assert mail.outbox == []
        assert not OrientationBooking.objects.exists()
        pane = _pane(client, guild)
        assert pane.count(f'data-orientation-type="{bed.pk}">Bed Basics</span>') == 2

    def it_skips_anyone_already_oriented_and_names_them(client: Client):
        lead = _login(client, "mo_skip_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        booked = MemberFactory(preferred_name="", full_legal_name="Sarah Laird")
        GuildMembershipFactory(guild=guild, member=booked)
        _completed_booking(booked, bed)
        fresh = [_follower(guild, name) for name in ("Ann", "Bea", "Cy")]
        response = _mark(client, guild, [booked, *fresh], bed)
        assert _toasts(response) == ["3 marked oriented, Sarah Laird already was"]
        assert OrientationRecord.objects.filter(orientation_type=bed).count() == 3
        assert not OrientationRecord.objects.filter(member=booked).exists()

    def it_says_so_when_everyone_ticked_already_was(client: Client):
        lead = _login(client, "mo_all_skip_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild)
        olive = _follower(guild, "Olive")
        OrientationRecordFactory(member=olive, orientation_type=bed)
        response = _mark(client, guild, [olive], bed)
        assert _toasts(response) == [f"0 marked oriented, {olive.staff_label} already was"]
        assert OrientationRecord.objects.filter(member=olive).count() == 1

    def it_refuses_a_type_from_another_guild_and_writes_nothing(client: Client):
        lead = _login(client, "mo_type_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        foreign = OrientationTypeFactory(guild=GuildFactory())
        response = _mark(client, guild, [_follower(guild, "Olive")], foreign)
        assert _toasts(response) == ["Pick an orientation from the list."]
        assert not OrientationRecord.objects.exists()

    def it_refuses_a_member_who_does_not_follow_the_guild(client: Client):
        lead = _login(client, "mo_member_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild)
        outsider = MemberFactory()
        response = _mark(client, guild, [_follower(guild, "Olive"), outsider], bed)
        assert _toasts(response) == ["Pick members who follow this guild."]
        assert not OrientationRecord.objects.exists()

    def it_refuses_nobody_ticked_and_a_future_date(client: Client):
        lead = _login(client, "mo_empty_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild)
        tomorrow = (timezone.localdate() + timedelta(days=1)).isoformat()
        response = _mark(client, guild, [], bed, completed_on=tomorrow)
        assert _toasts(response) == ["Tick at least one member.", "Pick today or a day in the past."]
        assert not OrientationRecord.objects.exists()


def describe_remove_orientation():
    def it_offers_remove_only_on_a_hand_record_behind_a_confirm(client: Client):
        lead = _login(client, "mo_rm_menu_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        compost = OrientationTypeFactory(guild=guild, name="Compost Care")
        recorded = _follower(guild, "Recorded")
        record = OrientationRecordFactory(member=recorded, orientation_type=bed)
        twice = _follower(guild, "Twice")
        OrientationRecordFactory(member=twice, orientation_type=bed)
        OrientationRecordFactory(member=twice, orientation_type=compost)
        _completed_booking(_follower(guild, "Booked"), bed)
        pane = _pane(client, guild)
        assert pane.count('data-testid="guild-member-remove-orientation"') == 3
        assert f"$dispatch('open-confirm', 'gm-remove-record-{record.pk}')\">Remove Orientation</button>" in pane
        assert ">Remove Orientation: Compost Care</button>" in pane
        assert f'action="{reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk])}"' in pane
        assert "Remove Recorded&#x27;s Bed Basics orientation? A booking they completed still counts." in pane

    def it_deletes_that_record_only_and_never_a_booking(client: Client):
        lead = _login(client, "mo_rm_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        olive = _follower(guild, "Olive")
        booking = _completed_booking(olive, bed)
        record = OrientationRecordFactory(member=olive, orientation_type=bed)
        response = client.post(reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk]))
        assert response.status_code == 302
        assert response["Location"].endswith("?tab=members")
        assert _toasts(response) == [f"Removed the Bed Basics orientation record for {olive.staff_label}."]
        assert not OrientationRecord.objects.filter(pk=record.pk).exists()
        booking.refresh_from_db()
        assert booking.is_completed

    def it_404s_a_record_on_another_guilds_type_or_for_a_non_follower(client: Client):
        lead = _login(client, "mo_rm_scope_lead")
        guild = GuildFactory(guild_lead=lead)
        foreign = OrientationRecordFactory(member=_follower(guild, "Olive"), orientation_type=OrientationTypeFactory())
        outsider = OrientationRecordFactory(
            member=MemberFactory(), orientation_type=OrientationTypeFactory(guild=guild)
        )
        for record in (foreign, outsider):
            response = client.post(reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk]))
            assert response.status_code == 404
        assert OrientationRecord.objects.count() == 2


def describe_who_may_post():
    def it_lets_staff_and_admins_mark(client: Client):
        guild = GuildFactory()
        bed = OrientationTypeFactory(guild=guild)
        olive, nell = _follower(guild, "Olive"), _follower(guild, "Nell")
        staffer = _login(client, "mo_staff")
        GuildStaffMembershipFactory(guild=guild, member=staffer)
        assert _toasts(_mark(client, guild, [olive], bed)) == ["1 marked oriented"]
        client.logout()
        _login(client, "mo_admin", fog_role=Member.FogRole.ADMIN)
        assert _toasts(_mark(client, guild, [nell], bed)) == ["1 marked oriented"]

    def it_403s_a_follower_another_guilds_lead_and_an_admin_previewing_as_a_member(client: Client):
        guild = GuildFactory()
        bed = OrientationTypeFactory(guild=guild)
        olive = _follower(guild, "Olive")
        record = OrientationRecordFactory(member=_follower(guild, "Nell"), orientation_type=bed)
        remove_url = reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk])
        follower = _login(client, "mo_follower")
        GuildMembershipFactory(guild=guild, member=follower)
        GuildFactory(guild_lead=follower)
        assert _mark(client, guild, [olive], bed).status_code == 403
        assert client.post(remove_url).status_code == 403
        client.logout()
        _login(client, "mo_preview", fog_role=Member.FogRole.ADMIN)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        assert _mark(client, guild, [olive], bed).status_code == 403
        assert client.post(remove_url).status_code == 403
        assert OrientationRecord.objects.count() == 1
