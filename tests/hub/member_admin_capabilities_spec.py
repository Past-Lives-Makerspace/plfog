"""The admin Member Permissions tab assigns/revokes AdminCapability rows via toggles,
and lets an admin edit a member's notification preferences for them."""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from core.models import NotificationPreference
from hub.forms import MemberCapabilitiesForm
from membership.models import AdminCapability, Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _member_user(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.full_legal_name = username.title()
    member.save()
    member.sync_user_permissions()
    return user


def _cap_post(**checked: bool) -> dict:
    """A capabilities-form POST: the form_id plus each checked capability toggle ('on')."""
    data: dict[str, str] = {"form_id": "capabilities"}
    for name, on in checked.items():
        if on:
            data[name] = "on"
    return data


def describe_capabilities_form():
    def it_initializes_from_the_members_existing_grants():
        member = _member_user("init").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        initial = MemberCapabilitiesForm.initial_for(member)
        assert initial["cap_class_approver"] is True
        assert initial["cap_space_approver"] is False

    def it_reports_selected_capabilities_from_the_checked_toggles():
        form = MemberCapabilitiesForm({"cap_class_approver": "on", "cap_billing_approver": "on"})
        assert form.is_valid()
        assert set(form.selected()) == {"class_approver", "billing_approver"}

    def it_offers_the_refunds_toggle():
        form = MemberCapabilitiesForm({"cap_refunds": "on"})
        assert form.is_valid()
        assert form.selected() == ["refunds"]
        assert form.fields["cap_refunds"].label == "Refunds"

    def it_initializes_the_refunds_toggle_from_an_existing_grant():
        member = _member_user("refinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.REFUNDS)
        assert MemberCapabilitiesForm.initial_for(member)["cap_refunds"] is True

    def it_offers_the_equipment_and_space_manager_toggles():
        # #502: EQUIPMENT was never on the form; SPACE_MANAGER is new. Both after Refunds.
        form = MemberCapabilitiesForm({"cap_equipment": "on", "cap_space_manager": "on"})
        assert form.is_valid()
        assert form.selected() == ["equipment", "space_manager"]
        fields = list(form.fields)
        after_refunds = fields.index("cap_refunds") + 1
        assert fields[after_refunds : after_refunds + 2] == ["cap_equipment", "cap_space_manager"]
        assert form.fields["cap_equipment"].label == "Equipment Administrator"
        assert form.fields["cap_space_manager"].label == "Space Manager"
        assert (
            form.fields["cap_space_manager"].help_text
            == (AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SPACE_MANAGER])
        )

    def it_initializes_the_new_toggles_from_existing_grants():
        member = _member_user("spaceinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.SPACE_MANAGER)
        initial = MemberCapabilitiesForm.initial_for(member)
        assert initial["cap_space_manager"] is True
        assert initial["cap_equipment"] is False

    def it_offers_the_webmaster_toggle_right_before_tour_guide():
        # Then Limited and Full Tour Guide (#1451), the two Social Media permissions (#1457) and Sell Your Work (#1557).
        form = MemberCapabilitiesForm({"cap_webmaster": "on"})
        assert form.is_valid()
        assert form.selected() == ["webmaster"]
        assert list(form.fields)[-7] == "cap_webmaster"
        assert form.fields["cap_webmaster"].label == "Webmaster"
        assert form.fields["cap_webmaster"].help_text == (
            "Gets an alert when an automation fails, such as the reminder emails, saying what broke and when. "
            "Admins can open its run history from the alert."
        )

    def it_initializes_the_webmaster_toggle_from_an_existing_grant():
        member = _member_user("webinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.WEBMASTER)
        assert MemberCapabilitiesForm.initial_for(member)["cap_webmaster"] is True

    def it_offers_the_can_create_events_toggle_right_before_webmaster():
        form = MemberCapabilitiesForm({"cap_event_creator": "on"})
        assert form.is_valid()
        assert form.selected() == ["event_creator"]
        fields = list(form.fields)
        assert fields[fields.index("cap_webmaster") - 1] == "cap_event_creator"
        assert form.fields["cap_event_creator"].label == "Can create events"
        assert (
            form.fields["cap_event_creator"].help_text
            == (AdminCapability.DESCRIPTIONS[AdminCapability.Capability.EVENT_CREATOR])
        )

    def it_offers_limited_then_full_tour_guide_before_the_social_media_permissions():
        # #947, #1451: the Tour Guide grant is named Limited here; Full, which visitors are offered, follows it.
        form = MemberCapabilitiesForm({"cap_tour_guide": "on", "cap_full_tour_guide": "on"})
        assert form.is_valid()
        assert form.selected() == ["tour_guide", "full_tour_guide"]
        assert list(form.fields)[-6:-4] == ["cap_tour_guide", "cap_full_tour_guide"]
        assert form.fields["cap_tour_guide"].label == "Limited Tour Guide"
        assert form.fields["cap_full_tour_guide"].label == "Full Tour Guide"
        assert (
            form.fields["cap_full_tour_guide"].help_text
            == (AdminCapability.DESCRIPTIONS[AdminCapability.Capability.FULL_TOUR_GUIDE])
        )

    def it_offers_social_media_manager_then_social_archive_viewer_before_sell_your_work():
        # #1457: the Social Media tab's two permissions, labelled and explained from AdminCapability.
        form = MemberCapabilitiesForm({"cap_social_media_manager": "on", "cap_social_archive_viewer": "on"})
        assert form.is_valid()
        assert form.selected() == ["social_media_manager", "social_archive_viewer"]
        assert list(form.fields)[-4:-2] == ["cap_social_media_manager", "cap_social_archive_viewer"]
        assert form.fields["cap_social_media_manager"].label == "Social Media Manager"
        assert form.fields["cap_social_archive_viewer"].label == "Social Archive Viewer"
        for name, capability in (
            ("cap_social_media_manager", AdminCapability.Capability.SOCIAL_MEDIA_MANAGER),
            ("cap_social_archive_viewer", AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER),
        ):
            assert form.fields[name].help_text == AdminCapability.DESCRIPTIONS[capability]

    def it_initializes_the_social_media_toggles_from_existing_grants():
        member = _member_user("socialinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_ARCHIVE_VIEWER)
        initial = MemberCapabilitiesForm.initial_for(member)
        assert initial["cap_social_archive_viewer"] is True
        assert initial["cap_social_media_manager"] is False

    def it_offers_sell_your_work_before_council_secretary_explained_from_admin_capability():
        # #1557: Sell Your Work is turned on one member at a time.
        form = MemberCapabilitiesForm({"cap_sell_your_work": "on"})
        assert form.is_valid()
        assert form.selected() == ["sell_your_work"]
        assert list(form.fields)[-2] == "cap_sell_your_work"
        assert form.fields["cap_sell_your_work"].label == "Sell Your Work"
        assert (
            form.fields["cap_sell_your_work"].help_text
            == AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SELL_YOUR_WORK]
        )

    def it_offers_council_secretary_last_explained_from_admin_capability():
        # #1737: the Council Secretary keeps the Council Reminders.
        form = MemberCapabilitiesForm({"cap_council_secretary": "on"})
        assert form.is_valid()
        assert form.selected() == ["council_secretary"]
        assert list(form.fields)[-1] == "cap_council_secretary"
        assert form.fields["cap_council_secretary"].label == "Council Secretary"
        assert (
            form.fields["cap_council_secretary"].help_text
            == AdminCapability.DESCRIPTIONS[AdminCapability.Capability.COUNCIL_SECRETARY]
        )

    def it_initializes_the_council_secretary_toggle_from_an_existing_grant():
        member = _member_user("secretaryinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.COUNCIL_SECRETARY)
        assert MemberCapabilitiesForm.initial_for(member)["cap_council_secretary"] is True

    def it_initializes_the_sell_your_work_toggle_from_an_existing_grant():
        member = _member_user("sellinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.SELL_YOUR_WORK)
        assert MemberCapabilitiesForm.initial_for(member)["cap_sell_your_work"] is True

    def it_initializes_the_tour_guide_toggle_from_an_existing_grant():
        member = _member_user("guideinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
        assert MemberCapabilitiesForm.initial_for(member)["cap_tour_guide"] is True

    def it_initializes_the_can_create_events_toggle_from_an_existing_grant():
        member = _member_user("creatorinit").member
        member.admin_capabilities.create(capability=AdminCapability.Capability.EVENT_CREATOR)
        initial = MemberCapabilitiesForm.initial_for(member)
        assert initial["cap_event_creator"] is True
        assert initial["cap_events_approver"] is False


def describe_admin_member_edit_permissions():
    def it_shows_the_sell_your_work_toggle_on_the_permissions_tab(client: Client):
        _member_user("sellboss", fog_role=Member.FogRole.ADMIN)
        target = _member_user("selltarget").member
        client.login(username="sellboss", password="pass")
        html = client.get(reverse("hub_admin_member_edit", args=[target.pk])).content.decode()
        assert 'name="cap_sell_your_work"' in html
        assert AdminCapability.DESCRIPTIONS[AdminCapability.Capability.SELL_YOUR_WORK] in html

    def it_grants_and_revokes_sell_your_work(client: Client):
        _member_user("sellgranter", fog_role=Member.FogRole.ADMIN)
        target = _member_user("sellgrantee").member
        client.login(username="sellgranter", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])
        client.post(url, _cap_post(cap_sell_your_work=True))
        assert target.has_admin_capability(AdminCapability.Capability.SELL_YOUR_WORK)
        client.post(url, _cap_post())
        assert not target.has_admin_capability(AdminCapability.Capability.SELL_YOUR_WORK)

    def it_grants_the_checked_capabilities(client: Client):
        _member_user("boss", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target").member
        client.login(username="boss", password="pass")
        response = client.post(
            reverse("hub_admin_member_edit", args=[target.pk]),
            _cap_post(cap_class_approver=True, cap_space_approver=True),
        )
        assert response.status_code == 302
        held = set(target.admin_capabilities.values_list("capability", flat=True))
        assert held == {"class_approver", "space_approver"}

    def it_grants_and_revokes_the_refunds_capability(client: Client):
        _member_user("refboss", fog_role=Member.FogRole.ADMIN)
        target = _member_user("reftarget").member
        client.login(username="refboss", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])

        client.post(url, _cap_post(cap_refunds=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"refunds"}

        client.post(url, _cap_post())
        assert target.admin_capabilities.count() == 0

    def it_renders_the_capability_toggles_on_the_permissions_tab(client: Client):
        _member_user("boss3", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target3").member
        target.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        client.login(username="boss3", password="pass")
        response = client.get(reverse("hub_admin_member_edit", args=[target.pk]))
        assert response.status_code == 200
        content = response.content.decode()
        assert 'name="cap_class_approver"' in content
        assert "CMS Administrator" in content
        assert "Billing Administrator" in content
        # Notifications live on their own tab (not under Permissions), rendering the matrix.
        assert "section === 'notifications'" in content
        assert "pl-notif-matrix" in content

    def it_renders_the_equipment_and_space_manager_toggles_on_the_permissions_tab(client: Client):
        _member_user("boss5", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target5").member
        target.admin_capabilities.create(capability=AdminCapability.Capability.SPACE_MANAGER)
        client.login(username="boss5", password="pass")
        content = client.get(reverse("hub_admin_member_edit", args=[target.pk])).content.decode()
        assert 'name="cap_equipment"' in content
        assert 'name="cap_space_manager"' in content
        assert "Equipment Administrator" in content
        assert "Space Manager" in content
        assert "Cannot add tools." in content

    def it_grants_and_revokes_the_equipment_and_space_manager_capabilities(client: Client):
        _member_user("boss6", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target6").member
        client.login(username="boss6", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])

        client.post(url, _cap_post(cap_equipment=True, cap_space_manager=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"equipment", "space_manager"}

        client.post(url, _cap_post(cap_space_manager=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"space_manager"}

        client.post(url, _cap_post())
        assert target.admin_capabilities.count() == 0

    def it_renders_and_grants_the_webmaster_toggle_on_the_permissions_tab(client: Client):
        _member_user("boss7", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target7").member
        client.login(username="boss7", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])

        content = client.get(url).content.decode()
        assert 'name="cap_webmaster"' in content
        # Anchored on the toggle's markup: a changelog entry quoting the copy cannot satisfy it.
        description = AdminCapability.DESCRIPTIONS[AdminCapability.Capability.WEBMASTER]
        assert f'<div class="pl-toggle-desc" id="id_cap_webmaster_helptext">{description}</div>' in content

        client.post(url, _cap_post(cap_webmaster=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"webmaster"}

        client.post(url, _cap_post())
        assert target.admin_capabilities.count() == 0

    def it_renders_and_round_trips_the_can_create_events_toggle_on_the_permissions_tab(client: Client):
        _member_user("boss8", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target8").member
        client.login(username="boss8", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])

        content = client.get(url).content.decode()
        assert 'name="cap_event_creator"' in content
        # Anchored on the toggle's markup: a changelog entry quoting the copy cannot satisfy it.
        description = AdminCapability.DESCRIPTIONS[AdminCapability.Capability.EVENT_CREATOR]
        assert f'<div class="pl-toggle-desc" id="id_cap_event_creator_helptext">{description}</div>' in content

        client.post(url, _cap_post(cap_event_creator=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"event_creator"}
        # The toggle comes back on: Django writes the id before ``checked``, so match the whole tag.
        assert re.search(
            r'<input type="checkbox" name="cap_event_creator"[^>]*\bchecked\b', client.get(url).content.decode()
        )

        client.post(url, _cap_post())
        assert target.admin_capabilities.count() == 0

    def it_renders_and_grants_the_tour_guide_toggle_on_the_permissions_tab(client: Client):
        _member_user("boss9", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target9").member
        client.login(username="boss9", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])

        content = client.get(url).content.decode()
        assert 'name="cap_tour_guide"' in content
        description = AdminCapability.DESCRIPTIONS[AdminCapability.Capability.TOUR_GUIDE]
        assert f'<div class="pl-toggle-desc" id="id_cap_tour_guide_helptext">{description}</div>' in content

        client.post(url, _cap_post(cap_tour_guide=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"tour_guide"}

        client.post(url, _cap_post())
        assert target.admin_capabilities.count() == 0

    def it_renders_both_tour_guide_tiers_and_full_keeps_limited_on(client: Client):
        # #1451: Full includes Limited, so saving Full alone keeps Limited; unticking Full leaves Limited.
        _member_user("boss10", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target10").member
        client.login(username="boss10", password="pass")
        url = reverse("hub_admin_member_edit", args=[target.pk])
        content = client.get(url).content.decode()
        assert 'name="cap_tour_guide"' in content and 'name="cap_full_tour_guide"' in content
        assert ">Limited Tour Guide<" in content and ">Full Tour Guide<" in content

        client.post(url, _cap_post(cap_full_tour_guide=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"tour_guide", "full_tour_guide"}

        client.post(url, _cap_post(cap_tour_guide=True))
        assert set(target.admin_capabilities.values_list("capability", flat=True)) == {"tour_guide"}

    def it_refuses_a_non_admin_granting_full_tour_guide(client: Client):
        # #1451: only an admin grants Full; the Permissions tab is admin only.
        guide = _member_user("guide11").member
        guide.admin_capabilities.create(capability=AdminCapability.Capability.TOUR_GUIDE)
        client.login(username="guide11", password="pass")
        response = client.post(
            reverse("hub_admin_member_edit", args=[guide.pk]), _cap_post(cap_tour_guide=True, cap_full_tour_guide=True)
        )
        assert response.status_code == 403
        assert not guide.has_admin_capability(AdminCapability.Capability.FULL_TOUR_GUIDE)

    def it_revokes_unchecked_capabilities(client: Client):
        _member_user("boss2", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target2").member
        target.admin_capabilities.create(capability=AdminCapability.Capability.CLASS_APPROVER)
        target.admin_capabilities.create(capability=AdminCapability.Capability.SPACE_APPROVER)
        client.login(username="boss2", password="pass")
        client.post(
            reverse("hub_admin_member_edit", args=[target.pk]),
            _cap_post(cap_class_approver=True),
        )
        held = set(target.admin_capabilities.values_list("capability", flat=True))
        assert held == {"class_approver"}

    def it_saves_the_members_notification_preferences_not_the_admins(client: Client):
        _member_user("boss4", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target4").member
        client.login(username="boss4", password="pass")
        # A notifications POST with no boxes checked turns every opt-out-able channel off
        # for the target — writing preference rows against the MEMBER, not the acting admin.
        response = client.post(
            reverse("hub_admin_member_edit", args=[target.pk]),
            {"form_id": "notifications"},
        )
        assert response.status_code == 302
        assert NotificationPreference.objects.filter(user=target.user).exists()
        assert not NotificationPreference.objects.filter(user__username="boss4").exists()

    def it_records_the_admin_as_who_flipped_the_members_switch(client: Client):
        # Later, "did they turn it off themselves?" has an answer: the row names the admin.
        boss = _member_user("boss5", fog_role=Member.FogRole.ADMIN)
        target = _member_user("target5").member
        client.login(username="boss5", password="pass")
        client.post(reverse("hub_admin_member_edit", args=[target.pk]), {"form_id": "notifications"})
        row = NotificationPreference.objects.get(
            user=target.user, event_key="instructor_class_approved", channel="email"
        )
        assert row.enabled is False
        assert row.changed_by == boss
        assert row.changed_at is not None
