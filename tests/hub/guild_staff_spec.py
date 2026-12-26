"""BDD specs for the guild Staff tab — co-leads, secretaries, treasurers, orientors.

Every staff role carries the same authority as the guild lead: staff can edit the
guild page and its classes, run orientations, and receive the same emails. Staff are
managed on the guild edit page's Staff tab. See ``GuildStaffMembership`` and
``membership.permissions``.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from membership.models import GuildStaffMembership, Member
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationAvailabilityFactory,
)
from tests.membership.factories import acting_admin

pytestmark = pytest.mark.django_db

Role = GuildStaffMembership.Role


def _member_user(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    if not member.full_legal_name:
        member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    return user


def describe_staff_tab_on_guild_edit():
    def it_shows_staff_context_and_add_form_to_a_lead(client: Client):
        lead = _member_user("s_lead")
        guild = GuildFactory(guild_lead=lead.member)
        co = _member_user("s_co")
        GuildStaffMembershipFactory(guild=guild, member=co.member, role=Role.CO_LEAD)
        client.login(username="s_lead", password="pass")
        response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
        assert response.status_code == 200
        rows = response.context["staff_rows"]
        assert [row.member_id for row in rows] == [co.member.pk]
        assert reverse("hub_guild_staff_add", args=[guild.pk]).encode() in response.content

    def it_offers_the_lead_in_the_candidate_list(client: Client):
        lead = _member_user("s_cand_lead")
        guild = GuildFactory(guild_lead=lead.member)
        fresh = _member_user("s_cand_fresh")
        client.login(username="s_cand_lead", password="pass")
        response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
        ids = set(response.context["staff_add_form"].fields["member"].queryset.values_list("pk", flat=True))
        assert fresh.member.pk in ids
        assert lead.member.pk in ids

    def it_says_a_lead_stays_lead_when_their_title_is_removed(client: Client):
        lead = _member_user("s_rm_lead")
        guild = GuildFactory(guild_lead=lead.member)
        GuildStaffMembershipFactory(guild=guild, member=lead.member, role=Role.ORIENTER)
        client.login(username="s_rm_lead", password="pass")
        page = client.get(reverse("hub_guild_edit", args=[guild.pk])).content.decode()
        assert "They stay the guild lead and lose only this title." in page
        assert "lose guild-lead access" not in page


def describe_GuildStaffAddForm():
    def _form(guild: object, data: dict[str, object], *, allow_co_lead: bool = False) -> object:
        from hub.forms import GuildStaffAddForm

        return GuildStaffAddForm(data, member_queryset=Member.objects.all(), guild=guild, allow_co_lead=allow_co_lead)

    def it_accepts_a_preset_role():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk, "role": Role.TREASURER.value})
        assert form.is_valid(), form.errors
        assert form.cleaned_data["role"] == Role.TREASURER.value
        assert form.cleaned_data["custom_title"] == ""

    def it_accepts_and_trims_a_custom_title():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk, "custom_title": "  Studio Technician  "})
        assert form.is_valid(), form.errors
        assert form.cleaned_data["custom_title"] == "Studio Technician"
        assert form.cleaned_data["role"] == ""

    def it_rejects_both_a_role_and_a_custom_title():
        member = MemberFactory()
        form = _form(
            GuildFactory(), {"member": member.pk, "role": Role.TREASURER.value, "custom_title": "Studio Technician"}
        )
        assert not form.is_valid()
        assert "not both" in " ".join(form.non_field_errors())

    def it_rejects_neither_a_role_nor_a_custom_title():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk})
        assert not form.is_valid()
        assert "Pick a role or type a custom title." in form.non_field_errors()

    def it_rejects_a_duplicate_preset_role_the_member_already_holds():
        guild = GuildFactory()
        member = MemberFactory()
        GuildStaffMembershipFactory(guild=guild, member=member, role=Role.SECRETARY)
        form = _form(guild, {"member": member.pk, "role": Role.SECRETARY.value})
        assert not form.is_valid()
        assert "is already" in " ".join(form.non_field_errors())

    def it_rejects_a_duplicate_custom_title_case_insensitively():
        guild = GuildFactory()
        member = MemberFactory()
        GuildStaffMembershipFactory(guild=guild, member=member, custom=True, custom_title="Studio Technician")
        form = _form(guild, {"member": member.pk, "custom_title": "studio technician"})
        assert not form.is_valid()
        assert "already holds the title" in " ".join(form.non_field_errors())

    def it_rejects_a_custom_title_that_matches_a_preset_role_label():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk, "custom_title": "treasurer"})
        assert not form.is_valid()
        assert "already a preset role" in " ".join(form.non_field_errors())

    def it_omits_co_lead_from_the_role_choices_for_non_admins():
        form = _form(GuildFactory(), {})
        values = [value for value, _ in form.fields["role"].choices]
        assert Role.CO_LEAD.value not in values
        assert Role.SECRETARY.value in values

    def it_offers_co_lead_when_allowed():
        form = _form(GuildFactory(), {}, allow_co_lead=True)
        values = [value for value, _ in form.fields["role"].choices]
        assert Role.CO_LEAD.value in values

    def it_rejects_a_co_lead_add_when_not_allowed():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk, "role": Role.CO_LEAD.value})
        assert not form.is_valid()
        assert "Only an admin can add a Co-Lead." in form.non_field_errors()

    def it_accepts_a_co_lead_add_when_allowed():
        member = MemberFactory()
        form = _form(GuildFactory(), {"member": member.pk, "role": Role.CO_LEAD.value}, allow_co_lead=True)
        assert form.is_valid(), form.errors
        assert form.cleaned_data["role"] == Role.CO_LEAD.value


def describe_guild_staff_add():
    def it_lets_a_lead_add_themself_as_orientor(client: Client):
        lead = _member_user("a_self_lead")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="a_self_lead", password="pass")
        client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": lead.member.pk, "role": Role.ORIENTER.value},
        )
        assert guild.staff_memberships.get(member=lead.member).role == Role.ORIENTER

    def it_refuses_the_lead_any_other_role_with_a_message(client: Client):
        lead = _member_user("a_self_treas")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="a_self_treas", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": lead.member.pk, "role": Role.TREASURER.value},
            follow=True,
        )
        assert "A lead can only be added as Orientor" in response.content.decode()
        assert not guild.staff_memberships.exists()

    def it_lets_a_lead_add_a_staff_member(client: Client):
        lead = _member_user("a_lead")
        guild = GuildFactory(guild_lead=lead.member)
        target = _member_user("a_target")
        client.login(username="a_lead", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "role": Role.TREASURER.value},
        )
        assert response.status_code == 302
        assert guild.staff_memberships.filter(member=target.member, role=Role.TREASURER).exists()

    def it_lets_a_lead_add_a_staff_member_with_a_custom_title(client: Client):
        lead = _member_user("a_custom_lead")
        guild = GuildFactory(guild_lead=lead.member)
        target = _member_user("a_custom_target")
        client.login(username="a_custom_lead", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "custom_title": "Studio Technician"},
        )
        assert response.status_code == 302
        sm = guild.staff_memberships.get(member=target.member)
        assert sm.role == ""
        assert sm.custom_title == "Studio Technician"
        page = client.get(reverse("hub_guild_edit", args=[guild.pk]))
        assert b"Studio Technician" in page.content

    def it_lets_a_staff_member_add_another_staff_member(client: Client):
        guild = GuildFactory()
        me = _member_user("a_staff")
        GuildStaffMembershipFactory(guild=guild, member=me.member, role=Role.CO_LEAD)
        target = _member_user("a_staff_target")
        client.login(username="a_staff", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "role": Role.SECRETARY.value},
        )
        assert response.status_code == 302
        assert guild.staff_memberships.filter(member=target.member).exists()

    def it_lets_an_admin_add_staff_to_a_leadless_guild(client: Client):
        _member_user("a_admin", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(guild_lead=None)
        target = _member_user("a_leadless_target")
        client.login(username="a_admin", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "role": Role.ORIENTER.value},
        )
        assert response.status_code == 302
        assert guild.staff_memberships.filter(member=target.member).exists()

    def it_forbids_an_unrelated_member(client: Client):
        guild = GuildFactory()
        _member_user("a_stranger")
        target = _member_user("a_stranger_target")
        client.login(username="a_stranger", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "role": Role.CO_LEAD.value},
        )
        assert response.status_code == 403
        assert not guild.staff_memberships.exists()

    def it_is_idempotent_for_a_duplicate_role(client: Client):
        lead = _member_user("a_dup_lead")
        guild = GuildFactory(guild_lead=lead.member)
        target = _member_user("a_dup_target")
        GuildStaffMembershipFactory(guild=guild, member=target.member, role=Role.SECRETARY)
        client.login(username="a_dup_lead", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": target.member.pk, "role": Role.SECRETARY.value},
        )
        assert response.status_code == 302
        assert guild.staff_memberships.filter(member=target.member, role=Role.SECRETARY).count() == 1

    def it_rejects_an_invalid_submission_without_adding(client: Client):
        lead = _member_user("a_inv")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="a_inv", password="pass")
        response = client.post(
            reverse("hub_guild_staff_add", args=[guild.pk]),
            {"member": "999999", "role": Role.CO_LEAD.value},
        )
        assert response.status_code == 302
        assert guild.staff_memberships.count() == 0

    def it_rejects_get(client: Client):
        lead = _member_user("a_get")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="a_get", password="pass")
        assert client.get(reverse("hub_guild_staff_add", args=[guild.pk])).status_code == 405

    def describe_co_lead_is_admin_only():
        def it_forbids_an_orienter_adding_a_co_lead(client: Client):
            guild = GuildFactory()
            orienter = _member_user("cl_orienter")
            GuildStaffMembershipFactory(guild=guild, member=orienter.member, role=Role.ORIENTER)
            target = _member_user("cl_orienter_target")
            client.login(username="cl_orienter", password="pass")
            response = client.post(
                reverse("hub_guild_staff_add", args=[guild.pk]),
                {"member": target.member.pk, "role": Role.CO_LEAD.value},
                follow=True,
            )
            assert not guild.staff_memberships.filter(role=Role.CO_LEAD).exists()
            assert any("Only an admin can add a Co-Lead." in str(m) for m in response.context["messages"])

        def it_forbids_the_guild_lead_adding_a_co_lead(client: Client):
            lead = _member_user("cl_lead")
            guild = GuildFactory(guild_lead=lead.member)
            target = _member_user("cl_lead_target")
            client.login(username="cl_lead", password="pass")
            response = client.post(
                reverse("hub_guild_staff_add", args=[guild.pk]),
                {"member": target.member.pk, "role": Role.CO_LEAD.value},
            )
            assert response.status_code == 302
            assert not guild.staff_memberships.exists()

        def it_lets_an_admin_add_a_co_lead(client: Client):
            _member_user("cl_admin", fog_role=Member.FogRole.ADMIN)
            guild = GuildFactory()
            target = _member_user("cl_admin_target")
            client.login(username="cl_admin", password="pass")
            response = client.post(
                reverse("hub_guild_staff_add", args=[guild.pk]),
                {"member": target.member.pk, "role": Role.CO_LEAD.value},
            )
            assert response.status_code == 302
            assert guild.staff_memberships.filter(member=target.member, role=Role.CO_LEAD).exists()

        def it_hides_the_co_lead_option_from_a_lead(client: Client):
            lead = _member_user("cl_ui_lead")
            guild = GuildFactory(guild_lead=lead.member)
            client.login(username="cl_ui_lead", password="pass")
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            assert b'value="co_lead"' not in response.content

        def it_offers_the_co_lead_option_to_an_admin(client: Client):
            _member_user("cl_ui_admin", fog_role=Member.FogRole.ADMIN)
            guild = GuildFactory()
            client.login(username="cl_ui_admin", password="pass")
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            assert b'value="co_lead"' in response.content

        def it_still_lets_a_lead_add_a_secretary(client: Client):
            lead = _member_user("cl_sec_lead")
            guild = GuildFactory(guild_lead=lead.member)
            target = _member_user("cl_sec_target")
            client.login(username="cl_sec_lead", password="pass")
            response = client.post(
                reverse("hub_guild_staff_add", args=[guild.pk]),
                {"member": target.member.pk, "role": Role.SECRETARY.value},
            )
            assert response.status_code == 302
            assert guild.staff_memberships.filter(member=target.member, role=Role.SECRETARY).exists()


def describe_guild_staff_remove():
    def it_lets_a_lead_remove_a_staff_member(client: Client):
        lead = _member_user("rm_lead")
        guild = GuildFactory(guild_lead=lead.member)
        target = _member_user("rm_target")
        sm = GuildStaffMembershipFactory(guild=guild, member=target.member, role=Role.ORIENTER)
        client.login(username="rm_lead", password="pass")
        response = client.post(reverse("hub_guild_staff_remove", args=[guild.pk, sm.pk]))
        assert response.status_code == 302
        assert not guild.staff_memberships.filter(pk=sm.pk).exists()

    def it_forbids_an_unrelated_member(client: Client):
        guild = GuildFactory()
        target = _member_user("rm_t2")
        sm = GuildStaffMembershipFactory(guild=guild, member=target.member, role=Role.CO_LEAD)
        _member_user("rm_stranger")
        client.login(username="rm_stranger", password="pass")
        response = client.post(reverse("hub_guild_staff_remove", args=[guild.pk, sm.pk]))
        assert response.status_code == 403
        assert guild.staff_memberships.filter(pk=sm.pk).exists()

    def it_404s_for_a_membership_on_another_guild(client: Client):
        lead = _member_user("rm_404")
        guild = GuildFactory(guild_lead=lead.member)
        other = GuildFactory()
        sm = GuildStaffMembershipFactory(guild=other, role=Role.CO_LEAD)
        client.login(username="rm_404", password="pass")
        assert client.post(reverse("hub_guild_staff_remove", args=[guild.pk, sm.pk])).status_code == 404

    def it_rejects_get(client: Client):
        lead = _member_user("rm_get")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="rm_get", password="pass")
        assert client.get(reverse("hub_guild_staff_remove", args=[guild.pk, 1])).status_code == 405


def describe_guild_lead_set():
    def it_lets_an_admin_set_a_lead(client: Client):
        _member_user("gl_admin", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(guild_lead=None)
        target = _member_user("gl_target")
        client.login(username="gl_admin", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": target.member.pk})
        assert response.status_code == 302
        guild.refresh_from_db()
        assert guild.guild_lead_id == target.member.pk

    def it_lets_an_admin_replace_the_lead(client: Client):
        _member_user("gl_admin2", fog_role=Member.FogRole.ADMIN)
        old = _member_user("gl_old_lead")
        guild = GuildFactory(guild_lead=old.member)
        new = _member_user("gl_new_lead")
        client.login(username="gl_admin2", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": new.member.pk})
        assert response.status_code == 302
        guild.refresh_from_db()
        assert guild.guild_lead_id == new.member.pk

    def it_says_the_old_leads_times_are_hidden_unless_they_are_staff(client: Client):
        _member_user("gl_hidden_admin", fog_role=Member.FogRole.ADMIN)
        old = MemberFactory(full_legal_name="Hidden Lead")
        guild = GuildFactory(guild_lead=old)
        OrientationAvailabilityFactory(guild=guild, orienter=old)
        client.login(username="gl_hidden_admin", password="pass")
        url = reverse("hub_guild_lead_set", args=[guild.pk])
        response = client.post(url, {"member": _member_user("gl_hidden_new").member.pk}, follow=True)
        notice = "Hidden Lead's orientation times are hidden. Add them as staff today to keep them."
        assert notice in [str(m) for m in response.context["messages"]]

        GuildStaffMembershipFactory(guild=guild, member=old, role=Role.ORIENTER)
        guild.assign_lead(old, changed_by=acting_admin())  # back as lead, still on staff
        response = client.post(url, {"member": _member_user("gl_hidden_newer").member.pk}, follow=True)
        assert not any("orientation times are hidden" in str(m) for m in response.context["messages"])

    def it_says_nothing_about_times_when_the_old_lead_had_none(client: Client):
        _member_user("gl_none_admin", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(guild_lead=MemberFactory())
        client.login(username="gl_none_admin", password="pass")
        response = client.post(
            reverse("hub_guild_lead_set", args=[guild.pk]),
            {"member": _member_user("gl_none_new").member.pk},
            follow=True,
        )
        assert not any("orientation times are hidden" in str(m) for m in response.context["messages"])

    def it_says_nothing_about_times_when_the_same_lead_is_set_again(client: Client):
        _member_user("gl_same_admin", fog_role=Member.FogRole.ADMIN)
        lead = _member_user("gl_same_lead")
        guild = GuildFactory(guild_lead=lead.member)
        client.login(username="gl_same_admin", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": lead.member.pk}, follow=True)
        assert not any("orientation times are hidden" in str(m) for m in response.context["messages"])

    def it_surfaces_the_command_style_warnings(client: Client):
        _member_user("gl_warn_admin", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory(guild_lead=None)
        unlinked = MemberFactory()  # no linked user account
        client.login(username="gl_warn_admin", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": unlinked.pk}, follow=True)
        guild.refresh_from_db()
        assert guild.guild_lead_id == unlinked.pk  # warned, not refused — mirrors set_guild_lead
        assert any("no linked user account" in str(m) for m in response.context["messages"])

    def it_forbids_the_guild_lead(client: Client):
        lead = _member_user("gl_lead")
        guild = GuildFactory(guild_lead=lead.member)
        target = _member_user("gl_lead_target")
        client.login(username="gl_lead", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": target.member.pk})
        assert response.status_code == 403
        guild.refresh_from_db()
        assert guild.guild_lead_id == lead.member.pk

    def it_forbids_an_orienter(client: Client):
        guild = GuildFactory()
        orienter = _member_user("gl_orienter")
        GuildStaffMembershipFactory(guild=guild, member=orienter.member, role=Role.ORIENTER)
        target = _member_user("gl_orienter_target")
        client.login(username="gl_orienter", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": target.member.pk})
        assert response.status_code == 403
        guild.refresh_from_db()
        assert guild.guild_lead_id is None

    def it_rejects_an_invalid_member_without_changing_the_lead(client: Client):
        _member_user("gl_inv_admin", fog_role=Member.FogRole.ADMIN)
        old = _member_user("gl_inv_old")
        guild = GuildFactory(guild_lead=old.member)
        client.login(username="gl_inv_admin", password="pass")
        response = client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": "999999"})
        assert response.status_code == 302
        guild.refresh_from_db()
        assert guild.guild_lead_id == old.member.pk

    def it_rejects_get(client: Client):
        _member_user("gl_get_admin", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory()
        client.login(username="gl_get_admin", password="pass")
        assert client.get(reverse("hub_guild_lead_set", args=[guild.pk])).status_code == 405

    def describe_the_staff_tab_control():
        def it_renders_for_an_admin(client: Client):
            _member_user("gl_ui_admin", fog_role=Member.FogRole.ADMIN)
            guild = GuildFactory()
            client.login(username="gl_ui_admin", password="pass")
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            assert reverse("hub_guild_lead_set", args=[guild.pk]).encode() in response.content
            assert response.context["lead_form"] is not None

        def it_does_not_render_for_the_guild_lead(client: Client):
            lead = _member_user("gl_ui_lead")
            guild = GuildFactory(guild_lead=lead.member)
            client.login(username="gl_ui_lead", password="pass")
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            assert reverse("hub_guild_lead_set", args=[guild.pk]).encode() not in response.content
            assert response.context["lead_form"] is None

        def it_does_not_render_for_an_orienter(client: Client):
            guild = GuildFactory()
            orienter = _member_user("gl_ui_orienter")
            GuildStaffMembershipFactory(guild=guild, member=orienter.member, role=Role.ORIENTER)
            client.login(username="gl_ui_orienter", password="pass")
            response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
            assert response.status_code == 200
            assert reverse("hub_guild_lead_set", args=[guild.pk]).encode() not in response.content


def describe_staff_gain_full_guild_lead_access():
    def it_lets_a_staff_member_open_the_guild_editor(client: Client):
        guild = GuildFactory()
        staff = _member_user("e_staff")
        GuildStaffMembershipFactory(guild=guild, member=staff.member, role=Role.SECRETARY)
        client.login(username="e_staff", password="pass")
        assert client.get(reverse("hub_guild_edit", args=[guild.pk])).status_code == 200

    def it_shows_staff_under_the_lead_section_on_the_public_page(client: Client):
        guild = GuildFactory()
        staff = _member_user("p_staff")
        GuildStaffMembershipFactory(guild=guild, member=staff.member, role=Role.TREASURER)
        client.login(username="p_staff", password="pass")
        response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
        assert response.status_code == 200
        assert b"Treasurer" in response.content
        assert staff.member.display_name.encode() in response.content


def describe_staff_one_row_per_title():
    """A member holding two titles is two rows, on the guild page and on the Staff tab (#1535)."""

    def it_shows_a_member_once_per_title_on_the_guild_page(client: Client):
        lead = _member_user("pp_lead")
        guild = GuildFactory(guild_lead=lead.member)
        staff = _member_user("pp_staff")
        orientor = GuildStaffMembershipFactory(guild=guild, member=staff.member, role=Role.ORIENTER)
        glaze = GuildStaffMembershipFactory(
            guild=guild, member=staff.member, custom=True, custom_title="Glaze Technician"
        )
        client.login(username="pp_lead", password="pass")
        content = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
        assert content.count(staff.member.display_name) == 2
        first = content.index(f'data-staff-card-row="{orientor.pk}"')
        second = content.index(f'data-staff-card-row="{glaze.pk}"')
        assert first < second
        assert "Orientor" in content[first:second]
        assert "Glaze Technician" in content[second:]

    def it_gives_each_title_its_own_row_and_remove_on_the_staff_tab(client: Client):
        lead = _member_user("bb_lead")
        guild = GuildFactory(guild_lead=lead.member)
        staff = _member_user("bb_staff")
        sm_role = GuildStaffMembershipFactory(guild=guild, member=staff.member, role=Role.ORIENTER)
        sm_custom = GuildStaffMembershipFactory(
            guild=guild, member=staff.member, custom=True, custom_title="Glaze Technician"
        )
        client.login(username="bb_lead", password="pass")
        response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
        assert [row.pk for row in response.context["staff_rows"]] == [sm_role.pk, sm_custom.pk]
        content = response.content.decode()
        assert f'data-staff-item="row:{sm_role.pk}"' in content
        assert f'data-staff-item="row:{sm_custom.pk}"' in content
        assert content.count(f'data-class-reviewer-row="{staff.member.pk}"') == 2
        # Each title has its own Remove control wired to that membership's confirm modal.
        assert f"del-staff-{sm_role.pk}" in content
        assert f"del-staff-{sm_custom.pk}" in content
        assert reverse("hub_guild_staff_order", args=[guild.pk]) in content


def describe_guild_staff_order():
    """The Staff tab's drag and arrows save the whole order to one route (#1535)."""

    def _post(client: Client, guild: object, order: str) -> object:
        return client.post(reverse("hub_guild_staff_order", args=[guild.pk]), {"order": order})  # type: ignore[attr-defined]

    def _guild_with_staff(lead_name: str) -> tuple[object, list[GuildStaffMembership]]:
        lead = _member_user(lead_name)
        guild = GuildFactory(guild_lead=lead.member)
        rows = [
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(full_legal_name=name), role=role)
            for name, role in (("Ann", Role.SECRETARY), ("Ben", Role.TREASURER), ("Cal", Role.ORIENTER))
        ]
        return guild, rows

    def it_saves_the_order_with_a_204_and_the_guild_page_follows(client: Client):
        guild, (ann, ben, cal) = _guild_with_staff("ord_lead")
        client.login(username="ord_lead", password="pass")
        response = _post(client, guild, f"row:{cal.pk},row:{ann.pk},row:{ben.pk}")
        assert response.status_code == 204
        assert [row.pk for row in guild.staff_layout()] == [cal.pk, ann.pk, ben.pk]  # type: ignore[attr-defined]
        content = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()  # type: ignore[attr-defined]
        positions = [content.index(f'data-staff-card-row="{row.pk}"') for row in (cal, ann, ben)]
        assert positions == sorted(positions)

    def it_lets_a_staff_member_and_an_admin_save_it(client: Client):
        guild, (ann, ben, cal) = _guild_with_staff("ord_lead2")
        staff_user = _member_user("ord_staff")
        GuildStaffMembershipFactory(guild=guild, member=staff_user.member, role=Role.ORIENTER)
        _member_user("ord_admin", fog_role=Member.FogRole.ADMIN)
        rows = [f"row:{row.pk}" for row in guild.staff_layout()]  # type: ignore[attr-defined]
        client.login(username="ord_staff", password="pass")
        assert _post(client, guild, ",".join(reversed(rows))).status_code == 204
        client.login(username="ord_admin", password="pass")
        assert _post(client, guild, ",".join(rows)).status_code == 204

    def it_refuses_anyone_who_cannot_edit_the_guild_as_the_staff_tab_does(client: Client):
        guild, (ann, ben, cal) = _guild_with_staff("ord_lead3")
        _member_user("ord_outsider")
        client.login(username="ord_outsider", password="pass")
        response = _post(client, guild, f"row:{cal.pk},row:{ann.pk},row:{ben.pk}")
        assert response.status_code == 403
        assert response.content == b"Forbidden"
        assert [row.pk for row in guild.staff_layout()] == [ann.pk, ben.pk, cal.pk]  # type: ignore[attr-defined]

    def it_takes_no_get(client: Client):
        guild, _rows = _guild_with_staff("ord_lead4")
        client.login(username="ord_lead4", password="pass")
        assert client.get(reverse("hub_guild_staff_order", args=[guild.pk])).status_code == 405  # type: ignore[attr-defined]

    @pytest.mark.parametrize(
        "order",
        [
            pytest.param("first_two", id="a row left out"),
            pytest.param("twice", id="a row named twice"),
            pytest.param("stranger", id="another guild's row"),
            pytest.param("row:x", id="not a token"),
            pytest.param("", id="empty"),
        ],
    )
    def it_refuses_a_stale_list_with_a_409_and_the_toast_and_moves_nothing(client: Client, order: str):
        import json

        guild, (ann, ben, cal) = _guild_with_staff(f"ord_stale_{order or 'empty'}".replace(":", "_"))
        stranger = GuildStaffMembershipFactory(role=Role.ORIENTER)
        orders = {
            "first_two": f"row:{cal.pk},row:{ann.pk}",
            "twice": f"row:{cal.pk},row:{cal.pk},row:{ann.pk},row:{ben.pk}",
            "stranger": f"row:{cal.pk},row:{ann.pk},row:{ben.pk},row:{stranger.pk}",
        }
        client.login(username=f"ord_stale_{order or 'empty'}".replace(":", "_"), password="pass")
        response = _post(client, guild, orders.get(order, order))
        assert response.status_code == 409
        toast = json.loads(response["HX-Trigger"])["showToast"]
        assert toast == {
            "message": "The list changed since this page loaded. Reload it and try again.",
            "type": "error",
        }
        assert [row.pk for row in guild.staff_layout()] == [ann.pk, ben.pk, cal.pk]  # type: ignore[attr-defined]


def describe_staff_list_query_counts():
    """The card and the Staff tab read the list in a fixed number of queries, however long it is (#1535)."""

    def _queries(client: Client, url: str) -> int:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as captured:
            assert client.get(url).status_code == 200
        return len(captured)

    def it_costs_the_same_with_two_rows_as_with_six(client: Client):
        lead = _member_user("qc_lead")
        guild = GuildFactory(guild_lead=lead.member)
        for _ in range(2):
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.ORIENTER)
            guild.add_staff_heading("Section")  # type: ignore[attr-defined]
        client.login(username="qc_lead", password="pass")
        page = reverse("hub_guild_detail", args=[guild.slug])
        tab = reverse("hub_guild_edit", args=[guild.pk])
        _queries(client, page), _queries(client, tab)  # warm the per-request caches
        before = (_queries(client, page), _queries(client, tab))
        for _ in range(4):
            GuildStaffMembershipFactory(guild=guild, member=MemberFactory(), role=Role.ORIENTER)
            guild.add_staff_heading("Section")  # type: ignore[attr-defined]
        assert (_queries(client, page), _queries(client, tab)) == before


def describe_staff_sections():
    """+ Add a section, rename in place and remove on the Staff tab, and the card that shows them (#1535)."""

    def _lead_guild(username: str) -> object:
        lead = _member_user(username)
        return GuildFactory(guild_lead=lead.member)

    def it_adds_a_section_last_and_the_guild_page_shows_it_with_its_rows(client: Client):
        guild = _lead_guild("sec_add")
        row = GuildStaffMembershipFactory(guild=guild, member=MemberFactory(full_legal_name="Ann"), role=Role.SECRETARY)
        client.login(username="sec_add", password="pass")
        response = client.post(
            reverse("hub_guild_staff_heading_add", args=[guild.pk]), {"name": "Work Studies"}, follow=True
        )
        assert response.redirect_chain[-1][0].endswith("?tab=staff")
        assert "Added the section Work Studies." in response.content.decode()
        heading = guild.staff_headings.get()  # type: ignore[attr-defined]
        assert guild.staff_layout() == [row, heading]  # type: ignore[attr-defined]
        assert f'data-staff-item="heading:{heading.pk}"' in response.content.decode()
        guild.reorder_staff([heading.staff_token, row.staff_token])  # type: ignore[attr-defined]
        content = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()  # type: ignore[attr-defined]
        assert content.index(f'data-staff-card-heading="{heading.pk}"') < content.index(
            f'data-staff-card-row="{row.pk}"'
        )
        assert ">Work Studies</h4>" in content

    def it_refuses_a_blank_name_and_adds_nothing(client: Client):
        guild = _lead_guild("sec_blank")
        client.login(username="sec_blank", password="pass")
        response = client.post(reverse("hub_guild_staff_heading_add", args=[guild.pk]), {"name": "   "}, follow=True)
        assert "Give the section a name." in response.content.decode()
        assert not guild.staff_headings.exists()  # type: ignore[attr-defined]

    def it_renames_a_section_and_answers_with_the_name(client: Client):
        guild = _lead_guild("sec_rename")
        heading = guild.add_staff_heading("Officers")  # type: ignore[attr-defined]
        client.login(username="sec_rename", password="pass")
        url = reverse("hub_guild_staff_heading_rename", args=[guild.pk, heading.pk])  # type: ignore[attr-defined]
        response = client.post(url, {"name": "Council"})
        assert response.json() == {"name": "Council"}
        heading.refresh_from_db()
        assert heading.name == "Council"

    def it_refuses_a_blank_rename_with_a_422_and_the_toast(client: Client):
        import json

        guild = _lead_guild("sec_rename_blank")
        heading = guild.add_staff_heading("Officers")  # type: ignore[attr-defined]
        client.login(username="sec_rename_blank", password="pass")
        url = reverse("hub_guild_staff_heading_rename", args=[guild.pk, heading.pk])  # type: ignore[attr-defined]
        response = client.post(url, {"name": ""})
        assert response.status_code == 422
        assert json.loads(response["HX-Trigger"])["showToast"]["message"] == "Give the section a name."
        heading.refresh_from_db()
        assert heading.name == "Officers"

    def it_removes_a_section_and_keeps_every_row(client: Client):
        guild = _lead_guild("sec_remove")
        row = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        heading = guild.add_staff_heading("Officers")  # type: ignore[attr-defined]
        client.login(username="sec_remove", password="pass")
        response = client.post(
            reverse("hub_guild_staff_heading_delete", args=[guild.pk, heading.pk]),
            follow=True,  # type: ignore[attr-defined]
        )
        assert "Removed the section Officers." in response.content.decode()
        assert guild.staff_layout() == [row]  # type: ignore[attr-defined]

    def it_saves_an_order_with_headings(client: Client):
        guild = _lead_guild("sec_order")
        row = GuildStaffMembershipFactory(guild=guild, role=Role.SECRETARY)
        heading = guild.add_staff_heading("Officers")  # type: ignore[attr-defined]
        client.login(username="sec_order", password="pass")
        response = client.post(
            reverse("hub_guild_staff_order", args=[guild.pk]),  # type: ignore[attr-defined]
            {"order": f"heading:{heading.pk},row:{row.pk}"},
        )
        assert response.status_code == 204
        assert guild.staff_layout() == [heading, row]  # type: ignore[attr-defined]

    def it_refuses_every_section_action_to_someone_who_cannot_edit_the_guild(client: Client):
        guild = _lead_guild("sec_gate_lead")
        heading = guild.add_staff_heading("Officers")  # type: ignore[attr-defined]
        _member_user("sec_gate_outsider")
        client.login(username="sec_gate_outsider", password="pass")
        for name, args in (
            ("hub_guild_staff_heading_add", [guild.pk]),  # type: ignore[attr-defined]
            ("hub_guild_staff_heading_rename", [guild.pk, heading.pk]),  # type: ignore[attr-defined]
            ("hub_guild_staff_heading_delete", [guild.pk, heading.pk]),  # type: ignore[attr-defined]
        ):
            response = client.post(reverse(name, args=args), {"name": "Taken"})
            assert (response.status_code, response.content) == (403, b"Forbidden")
        heading.refresh_from_db()
        assert heading.name == "Officers"
        assert guild.staff_headings.count() == 1  # type: ignore[attr-defined]

    def it_404s_a_section_of_another_guild(client: Client):
        guild = _lead_guild("sec_other")
        stranger = GuildFactory().add_staff_heading("Elsewhere")
        client.login(username="sec_other", password="pass")
        for name in ("hub_guild_staff_heading_rename", "hub_guild_staff_heading_delete"):
            response = client.post(reverse(name, args=[guild.pk, stranger.pk]), {"name": "Mine"})  # type: ignore[attr-defined]
            assert response.status_code == 404
        stranger.refresh_from_db()
        assert stranger.name == "Elsewhere"
