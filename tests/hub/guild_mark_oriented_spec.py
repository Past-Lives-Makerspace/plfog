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
    CubbyFactory,
    CubbyRentalFactory,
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
    ShelfUnitFactory,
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


def describe_the_selection():
    def it_gives_each_row_a_checkbox_and_the_head_a_select_all_for_the_rows_shown(client: Client):
        lead = _login(client, "mo_pick_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        olive = MemberFactory(preferred_name="Olive", _pre_signup_email="olive@example.com")
        GuildMembershipFactory(guild=guild, member=olive)
        _follower(guild, "Nell")
        pane = _pane(client, guild)
        assert pane.count("data-members-pick ") == 2
        assert f'value="{olive.pk}" x-model="picked" aria-label="Select Olive" data-members-pick' in pane
        assert 'data-state="not" data-name="Olive" data-email="olive@example.com"' in pane
        assert ':checked="allShown()" @change="toggleAll($event.target.checked)"' in pane
        assert "this.show === 'all' || this.show === box.dataset.state" in pane

    def it_shows_the_bar_with_the_count_mark_oriented_email_and_clear(client: Client):
        lead = _login(client, "mo_bar_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        _follower(guild, "Olive")
        bar = _pane(client, guild).split('data-testid="guild-members-selection"', 1)[1].split("</div>", 1)[0]
        assert "x-text=\"picked.length + ' selected'\"" in _pane(client, guild)
        assert (
            '@click="mark()" data-testid="guild-members-mark-oriented" data-guidance-target="guild.members-mark-oriented">Mark Oriented</button>'
        ) in bar
        assert 'data-guidance-target="guild.members-actions"' in _pane(client, guild)
        assert ':href="mailto()" hx-boost="false" data-testid="guild-members-email">Email</a>' in bar
        assert '@click="picked = []" data-testid="guild-members-clear">Clear</button>' in bar

    def it_puts_the_chosen_emails_in_bcc_and_leaves_out_members_without_one(client: Client):
        lead = _login(client, "mo_bcc_lead")
        guild = GuildFactory(guild_lead=lead)
        GuildMembershipFactory(guild=guild, member=MemberFactory(preferred_name="Nomail", _pre_signup_email=""))
        pane = _pane(client, guild)
        assert 'data-name="Nomail" data-email=""' in pane
        assert "'mailto:?bcc=' + this.chosen().map((box) => box.dataset.email).filter(Boolean)" in pane

    def it_leaves_mark_oriented_out_of_the_bar_without_a_type(client: Client):
        lead = _login(client, "mo_none_lead")
        guild = GuildFactory(guild_lead=lead)
        _follower(guild, "Olive")
        pane = _pane(client, guild)
        assert 'data-testid="guild-members-selection"' in pane
        assert 'data-testid="guild-members-mark-oriented"' not in pane
        assert 'data-testid="member-action-mark-oriented"' not in pane
        assert "guild-mark-oriented-title" not in pane


def describe_the_modal():
    def it_asks_only_orientation_date_and_note_under_the_names(client: Client):
        lead = _login(client, "mo_modal_lead")
        guild = GuildFactory(guild_lead=lead, name="Gardeners")
        own = OrientationTypeFactory(guild=guild, name="Bed Basics")
        tool = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=guild, name="Tiller"), name="Tiller")
        OrientationTypeFactory(guild=GuildFactory(), name="Elsewhere Type")
        _follower(guild, "Olive")
        pane = _pane(client, guild)
        form = pane.split('data-testid="mark-oriented-form"', 1)[1].split("</form>", 1)[0]
        assert 'id="guild-mark-oriented-title" x-text="title">Mark Members Oriented</h2>' in pane
        assert "'Mark ' + members.length + (members.length === 1 ? ' Member' : ' Members') + ' Oriented'" in pane
        assert '<template x-for="person in members" :key="person.pk"><input type="hidden" name="members"' in form
        assert "</span>. No charge, nothing is sent.</p>" in form
        assert f'<option value="{own.pk}">Gardeners — Bed Basics</option>' in form
        assert f'<option value="{tool.pk}">' in form
        assert "Elsewhere Type" not in form
        assert f'name="completed_on" value="{timezone.localdate().isoformat()}"' in form
        assert 'name="note"' in form
        assert 'type="checkbox"' not in form and 'type="search"' not in form
        assert "data-pl-busy>Mark Oriented</button>" in form
        assert f'action="{reverse("hub_guild_mark_oriented", args=[guild.pk])}"' in pane

    def it_labels_a_retired_type(client: Client):
        lead = _login(client, "mo_retired_lead")
        guild = GuildFactory(guild_lead=lead, name="Retirees")
        OrientationTypeFactory(guild=guild, name="Old Way", is_active=False)
        _follower(guild, "Olive")
        assert "Retirees — Old Way (retired)</option>" in _pane(client, guild)

    def it_opens_from_a_rows_menu_for_that_one_member(client: Client):
        lead = _login(client, "mo_row_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        olive = _follower(guild, "Olive")
        pane = _pane(client, guild)
        assert (
            f"$dispatch('pl-mark-oriented', {{members: [{{pk: '{olive.pk}', name: 'Olive'}}]}}); "
            "$dispatch('open-modal', 'guild-mark-oriented')\">"
        ) in pane
        assert "Mark Oriented</button>" in pane.split('data-testid="member-action-mark-oriented"', 1)[1][:900]


def describe_role_pills():
    def it_shows_lead_staff_teacher_and_cubby_beside_the_name(client: Client):
        lead = _login(client, "mo_pill_lead")
        guild = GuildFactory(guild_lead=lead)
        GuildMembershipFactory(guild=guild, member=lead)
        staffer, teacher, renter = _follower(guild, "Staffer"), _follower(guild, "Teacher"), _follower(guild, "Renter")
        _follower(guild, "Plain")
        GuildStaffMembershipFactory(guild=guild, member=staffer)
        guild.approved_teachers.add(teacher)
        CubbyRentalFactory(member=renter, cubby=CubbyFactory(unit=ShelfUnitFactory(guild=guild), label="B3"))
        pane = _pane(client, guild)
        assert '<span class="hub-pill hub-pill--ok" data-role="lead">Lead</span>' in pane
        assert '<span class="hub-pill hub-pill--neutral" data-role="staff">Staff</span>' in pane
        assert '<span class="hub-pill hub-pill--neutral" data-role="teacher">Teacher</span>' in pane
        assert '<span class="hub-pill hub-pill--neutral" data-role="cubby">Cubby B3</span>' in pane
        assert pane.count('data-fact="roles"') == 4


def describe_the_row_menu():
    def it_reads_in_the_approved_order_with_links_that_preselect_the_member(client: Client):
        lead = _login(client, "mo_menu_lead")
        guild = GuildFactory(guild_lead=lead)
        OrientationTypeFactory(guild=guild)
        olive = MemberFactory(preferred_name="Olive", _pre_signup_email="olive@example.com")
        GuildMembershipFactory(guild=guild, member=olive)
        pane = _pane(client, guild)
        menu = pane.split('aria-label="Actions for Olive"', 1)[1].split("</tr>", 1)[0]
        order = [
            'data-testid="member-action-email"',
            'data-testid="member-action-mark-oriented"',
            'data-testid="member-action-book"',
            'class="pl-row-menu__divider"',
            'data-testid="member-action-cubby"',
            'data-testid="member-action-staff"',
            'data-testid="member-action-teach"',
        ]
        assert [menu.index(marker) for marker in order] == sorted(menu.index(marker) for marker in order)
        assert f"{reverse('hub_orientations')}?view=bookings&amp;guild={guild.pk}&amp;member={olive.pk}" in menu
        assert f"{reverse('hub_guild_cubbies_rentals', args=[guild.pk])}?member={olive.pk}" in menu
        assert f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff&amp;member={olive.pk}" in menu
        assert f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=teachers&amp;member={olive.pk}" in menu
        assert "Approve to Teach</a>" in menu
        assert "Edit Member" not in menu and 'data-testid="member-action-edit"' not in menu

    def it_offers_remove_from_teachers_behind_a_confirm_once_approved(client: Client):
        lead = _login(client, "mo_unteach_lead")
        guild = GuildFactory(guild_lead=lead)
        teacher = _follower(guild, "Teacher")
        guild.approved_teachers.add(teacher)
        pane = _pane(client, guild)
        assert f"$dispatch('open-confirm', 'gm-unteach-{guild.pk}-{teacher.pk}')\">" in pane
        assert "Remove from Teachers</button>" in pane
        assert f'action="{reverse("hub_guild_approved_teacher_remove", args=[guild.pk, teacher.pk])}"' in pane
        assert 'data-testid="member-action-teach"' not in pane

    def it_ends_with_edit_member_for_an_admin_only(client: Client):
        guild = GuildFactory()
        olive = _follower(guild, "Olive")
        _login(client, "mo_menu_admin", fog_role=Member.FogRole.ADMIN)
        menu = _pane(client, guild).split('aria-label="Actions for Olive"', 1)[1].split("</tr>", 1)[0]
        edit = f'href="{reverse("hub_admin_member_edit", args=[olive.pk])}"'
        assert edit in menu
        assert menu.index('data-testid="member-action-staff"') < menu.index(edit)
        assert "Edit Member</a>" in menu


def describe_marking():
    def it_records_each_chosen_follower_silently_and_free(client: Client):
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

    def it_marks_a_listed_member_who_does_not_follow_the_guild(client: Client):
        lead = _login(client, "mo_member_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild)
        outsider = MemberFactory(show_in_directory=True)
        response = _mark(client, guild, [_follower(guild, "Olive"), outsider], bed)
        assert _toasts(response) == ["2 marked oriented"]
        assert OrientationRecord.objects.filter(member=outsider, orientation_type=bed).exists()

    def it_refuses_a_lead_a_member_hidden_from_the_directory_who_does_not_follow(client: Client):
        lead = _login(client, "mo_hidden_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild)
        hidden = MemberFactory(show_in_directory=False)
        response = _mark(client, guild, [_follower(guild, "Olive"), hidden], bed)
        assert _toasts(response) == ["Pick members from the Member Directory or your guild."]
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
        assert pane.count('data-testid="member-action-remove-orientation"') == 3
        assert f"$dispatch('open-confirm', 'gm-remove-record-{record.pk}')\">" in pane
        assert "Remove Orientation</button>" in pane
        assert "Remove Orientation: Compost Care</button>" in pane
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

    def it_404s_a_record_on_another_guilds_type(client: Client):
        lead = _login(client, "mo_rm_scope_lead")
        guild = GuildFactory(guild_lead=lead)
        foreign = OrientationRecordFactory(member=_follower(guild, "Olive"), orientation_type=OrientationTypeFactory())
        response = client.post(reverse("hub_guild_orientation_record_remove", args=[guild.pk, foreign.pk]))
        assert response.status_code == 404
        assert OrientationRecord.objects.count() == 1

    def it_removes_the_record_of_a_member_who_does_not_follow_the_guild(client: Client):
        lead = _login(client, "mo_rm_outsider_lead")
        guild = GuildFactory(guild_lead=lead)
        record = OrientationRecordFactory(member=MemberFactory(), orientation_type=OrientationTypeFactory(guild=guild))
        response = client.post(reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk]))
        assert response.status_code == 302
        assert not OrientationRecord.objects.exists()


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
