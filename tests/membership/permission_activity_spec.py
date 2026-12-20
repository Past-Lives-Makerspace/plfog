"""BDD specs for permission changes in the Activity Feed and the leadership activity channel (#1361).

Every permission turned on or off (a capability, Instructor, Admin, Class Reviewer, a guild lead,
a guild staff role, and the two self serve grants) writes one ``PERMISSION_GRANTED`` or
``PERMISSION_REMOVED`` row per permission, naming who did it, and posts one line to the Activity
log webhook once the save commits. A save that changes nothing writes nothing.

Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes.factories import ClassOfferingFactory
from core.activity_log import activity_message
from core.models import SiteActivity, SiteConfiguration
from membership import permission_grants
from membership.models import AdminCapability, Guild, GuildStaffMembership, Member
from membership.services.account_deletion import delete_own_account
from tests.membership.factories import (
    GuildFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    acting_admin,
)

pytestmark = pytest.mark.django_db

Cap = AdminCapability.Capability
Kind = SiteActivity.Kind
PASSWORD = "pw12345!"
WEBHOOK = "https://discord.com/api/webhooks/1361/activity"


def _person(username: str, preferred: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    """An active member who goes by ``preferred``, with a legal name the Discord line must never show."""
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password=PASSWORD)
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.preferred_name = preferred
    member.full_legal_name = f"{preferred} Quillwhistle"
    member.save(update_fields=["status", "fog_role", "preferred_name", "full_legal_name"])
    member.sync_user_permissions()
    return member


@pytest.fixture
def felix() -> Member:
    return _person("felixadmin", "Felixar", fog_role=Member.FogRole.ADMIN)


@pytest.fixture
def mel() -> Member:
    return _person("melmember", "Melisande")


@pytest.fixture
def admin_client(client: Client, felix: Member) -> Client:
    client.login(username="felixadmin", password=PASSWORD)
    return client


def _rows() -> list[SiteActivity]:
    return list(SiteActivity.objects.filter(kind__in=[Kind.PERMISSION_GRANTED, Kind.PERMISSION_REMOVED]).order_by("pk"))


def _lines() -> list[str]:
    """Each permission row's Discord line, without its link."""
    return [activity_message(row).rsplit(" · [Link](<", 1)[0] for row in _rows()]


def _guild(name: str) -> Guild:
    return GuildFactory(name=name)


def describe_capabilities():
    def it_writes_one_row_per_capability_a_save_turns_on_and_off(
        admin_client: Client, felix: Member, mel: Member, django_capture_on_commit_callbacks
    ):
        mel.sync_admin_capabilities([Cap.WEBMASTER], granted_by=felix.user)
        SiteActivity.objects.all().delete()
        url = reverse("hub_admin_member_edit", args=[mel.pk])
        with django_capture_on_commit_callbacks(execute=True):
            admin_client.post(url, {"form_id": "capabilities", "cap_billing_approver": "on", "cap_refunds": "on"})
        assert _lines() == [
            "Granted Billing Administrator to Melisande · Felixar",
            "Granted Refunds to Melisande · Felixar",
            "Removed Webmaster from Melisande · Felixar",
        ]
        assert [row.payload for row in _rows()] == [
            {"grant": Cap.BILLING_APPROVER, "change": "granted"},
            {"grant": Cap.REFUNDS, "change": "granted"},
            {"grant": Cap.WEBMASTER, "change": "removed"},
        ]
        assert {(row.actor, row.target) for row in _rows()} == {(felix.user, mel)}

    def it_writes_nothing_for_a_save_that_changes_nothing(admin_client: Client, felix: Member, mel: Member):
        mel.sync_admin_capabilities([Cap.REFUNDS], granted_by=felix.user)
        SiteActivity.objects.all().delete()
        admin_client.post(
            reverse("hub_admin_member_edit", args=[mel.pk]), {"form_id": "capabilities", "cap_refunds": "on"}
        )
        assert _rows() == []

    def it_logs_a_view_as_toggle_on_and_off_naming_the_admin_themself(admin_client: Client, felix: Member):
        url = reverse("hub_view_as_capability_set")
        for enabled in (True, True, False, False):
            admin_client.post(
                url, json.dumps({"capability": Cap.WEBMASTER, "enabled": enabled}), content_type="application/json"
            )
        assert _lines() == ["Granted Webmaster to Felixar · Felixar", "Removed Webmaster from Felixar · Felixar"]

    def it_writes_no_permission_row_for_the_account_deletion_sweep(felix: Member, mel: Member):
        mel.sync_admin_capabilities([Cap.REFUNDS, Cap.WEBMASTER], granted_by=felix.user)
        SiteActivity.objects.all().delete()
        delete_own_account(mel)
        assert _rows() == []
        assert not mel.admin_capabilities.exists()


def describe_instructor():
    def it_logs_on_and_off_from_the_member_edit_page(admin_client: Client, mel: Member):
        url = reverse("hub_admin_member_teaching", args=[mel.pk])
        admin_client.post(url, {"action": "grant"})
        admin_client.post(url, {"action": "grant"})
        admin_client.post(url, {"action": "revoke"})
        admin_client.post(url, {"action": "revoke"})
        assert _lines() == ["Granted Instructor to Melisande · Felixar", "Removed Instructor from Melisande · Felixar"]

    def it_logs_on_and_off_from_view_as(admin_client: Client):
        url = reverse("hub_view_as_instructor_set")
        admin_client.post(url, json.dumps({"enabled": True}), content_type="application/json")
        admin_client.post(url, json.dumps({"enabled": False}), content_type="application/json")
        assert _lines() == ["Granted Instructor to Felixar · Felixar", "Removed Instructor from Felixar · Felixar"]

    def it_logs_the_role_dropdowns_instructor_naming_who_saved(felix: Member, mel: Member):
        mel.apply_admin_role(Member.ADMIN_ROLE_INSTRUCTOR, granted_by=felix.user)
        mel.apply_admin_role(Member.ADMIN_ROLE_INSTRUCTOR, granted_by=felix.user)
        assert _lines() == ["Granted Instructor to Melisande · Felixar"]
        assert not SiteActivity.objects.filter(kind=Kind.TEACHING_GRANTED).exists()

    def it_logs_one_row_when_only_the_page_half_was_missing(felix: Member, mel: Member):
        mel.grant_teaching(granted_by=felix)
        mel.grant_instructor(by=felix.user)
        assert _lines() == ["Granted Instructor to Melisande · Felixar"]

    def it_logs_one_row_when_only_the_page_half_was_left(felix: Member, mel: Member):
        mel.instructor_slug = "melisande-page"
        mel.save(update_fields=["instructor_slug"])
        mel.revoke_instructor(by=felix.user)
        assert _lines() == ["Removed Instructor from Melisande · Felixar"]

    def it_words_host_a_class_as_the_members_own_doing(mel: Member):
        mel.become_instructor()
        mel.become_instructor()
        assert _lines() == ["Melisande made themselves an Instructor · Melisande"]
        assert not SiteActivity.objects.filter(kind=Kind.INSTRUCTOR_SELF_SERVE).exists()


def describe_the_admin_role():
    def it_logs_member_to_admin_and_back(felix: Member, mel: Member):
        mel.apply_admin_role(Member.FogRole.ADMIN, granted_by=felix.user)
        mel.apply_admin_role(Member.FogRole.ADMIN, granted_by=felix.user)
        mel.apply_admin_role(Member.FogRole.MEMBER, granted_by=felix.user)
        mel.apply_admin_role(Member.FogRole.MEMBER, granted_by=felix.user)
        assert _lines() == ["Granted Admin to Melisande · Felixar", "Removed Admin from Melisande · Felixar"]

    @pytest.mark.parametrize("role", [Member.ADMIN_ROLE_GUEST, Member.ADMIN_ROLE_INSTRUCTOR])
    def it_logs_admin_removed_when_the_dropdown_picks_another_role(role: str, felix: Member):
        other = _person("otheradmin", "Thessaly", fog_role=Member.FogRole.ADMIN)
        other.apply_admin_role(role, granted_by=felix.user)
        assert "Removed Admin from Thessaly · Felixar" in _lines()

    def it_logs_set_fog_role_on_and_off(felix: Member, mel: Member):
        mel.set_fog_role(Member.FogRole.ADMIN, changed_by=felix)
        mel.set_fog_role(Member.FogRole.ADMIN, changed_by=felix)
        mel.set_fog_role(Member.FogRole.MEMBER, changed_by=felix)
        assert _lines() == ["Granted Admin to Melisande · Felixar", "Removed Admin from Melisande · Felixar"]


def describe_class_reviewer():
    def it_logs_the_staff_tab_switch_on_and_off_naming_the_guild(admin_client: Client, mel: Member):
        guild = _guild("Thornwood Shop")
        GuildStaffMembershipFactory(guild=guild, member=mel, role=GuildStaffMembership.Role.SECRETARY)
        url = reverse("hub_guild_staff_class_reviewer", args=[guild.pk, mel.pk])
        for data in ({"on": "on"}, {"on": "on"}, {}, {}):
            admin_client.post(url, data)
        assert _lines() == [
            "Granted Class Reviewer for Thornwood Shop to Melisande · Felixar",
            "Removed Class Reviewer for Thornwood Shop from Melisande · Felixar",
        ]
        assert _rows()[0].payload == {
            "grant": AdminCapability.CLASS_REVIEWER,
            "change": "granted",
            "guild_id": guild.pk,
            "guild_name": "Thornwood Shop",
        }

    def it_logs_add_staff_with_the_reviewer_switch(admin_client: Client, mel: Member):
        guild = _guild("Thornwood Shop")
        data = {
            "member": mel.pk,
            "role": GuildStaffMembership.Role.TREASURER,
            "custom_title": "",
            "class_reviewer": "on",
        }
        admin_client.post(reverse("hub_guild_staff_add", args=[guild.pk]), data)
        assert _lines() == [
            "Added Melisande to Thornwood Shop staff as Treasurer · Felixar",
            "Granted Class Reviewer for Thornwood Shop to Melisande · Felixar",
        ]

    def it_logs_only_the_reviewer_for_an_existing_staffer_switched_on_from_guild_roles(
        admin_client: Client, mel: Member
    ):
        guild = _guild("Thornwood Shop")
        GuildStaffMembershipFactory(guild=guild, member=mel, role=GuildStaffMembership.Role.SECRETARY)
        url = reverse("hub_admin_member_guild_staff_add", args=[mel.pk])
        admin_client.post(url, {"guild": guild.pk, "role": "", "custom_title": "", "class_reviewer": "on"})
        assert _lines() == ["Granted Class Reviewer for Thornwood Shop to Melisande · Felixar"]


def describe_guild_staff():
    def it_logs_a_preset_and_a_custom_title_added_and_removed_from_the_member_edit_page(
        admin_client: Client, mel: Member
    ):
        guild = _guild("Ember Jewelry")
        add = reverse("hub_admin_member_guild_staff_add", args=[mel.pk])
        admin_client.post(add, {"guild": guild.pk, "role": GuildStaffMembership.Role.TREASURER, "custom_title": ""})
        admin_client.post(add, {"guild": guild.pk, "role": "", "custom_title": "Kiln Keeper"})
        for staff in guild.staff_memberships.order_by("pk"):
            admin_client.post(reverse("hub_admin_member_guild_staff_remove", args=[mel.pk, staff.pk]))
        assert _lines() == [
            "Added Melisande to Ember Jewelry staff as Treasurer · Felixar",
            "Added Melisande to Ember Jewelry staff as Kiln Keeper · Felixar",
            "Removed Melisande as Treasurer of Ember Jewelry · Felixar",
            "Removed Melisande as Kiln Keeper of Ember Jewelry · Felixar",
        ]
        assert _rows()[1].payload == {
            "grant": permission_grants.GUILD_STAFF,
            "change": "granted",
            "guild_id": guild.pk,
            "guild_name": "Ember Jewelry",
            "title": "Kiln Keeper",
        }

    def it_logs_the_staff_tab_remove_and_the_reviewer_going_with_the_last_row(admin_client: Client, mel: Member):
        guild = _guild("Ember Jewelry")
        staff = GuildStaffMembershipFactory(
            guild=guild, member=mel, role=GuildStaffMembership.Role.ORIENTER, can_review_classes=True
        )
        admin_client.post(reverse("hub_guild_staff_remove", args=[guild.pk, staff.pk]))
        assert _lines() == [
            "Removed Melisande as Orientor of Ember Jewelry · Felixar",
            "Removed Class Reviewer for Ember Jewelry from Melisande · Felixar",
        ]

    def it_keeps_the_reviewer_while_another_row_here_reviews(felix: Member, mel: Member):
        guild = _guild("Ember Jewelry")
        GuildStaffMembershipFactory(
            guild=guild, member=mel, role=GuildStaffMembership.Role.ORIENTER, can_review_classes=True
        )
        dropped = GuildStaffMembershipFactory(
            guild=guild, member=mel, role=GuildStaffMembership.Role.SECRETARY, can_review_classes=True
        )
        guild.remove_staff(dropped, changed_by=felix.user)
        assert _lines() == ["Removed Melisande as Secretary of Ember Jewelry · Felixar"]


def describe_guild_lead():
    def it_logs_a_new_lead_from_the_staff_tab_naming_the_one_replaced(admin_client: Client, mel: Member):
        kate = _person("katelead", "Katriona")
        guild = GuildFactory(name="Clayfire Ceramics", guild_lead=kate)
        admin_client.post(reverse("hub_guild_lead_set", args=[guild.pk]), {"member": mel.pk})
        # Discord shows the brackets as typed; the line escapes them so they never form a link.
        assert _lines() == [r"Made Melisande lead of Clayfire Ceramics \(replacing Katriona\) · Felixar"]
        assert _rows()[0].payload == {
            "grant": permission_grants.GUILD_LEAD,
            "change": "granted",
            "guild_id": guild.pk,
            "guild_name": "Clayfire Ceramics",
            "replaced_id": kate.pk,
        }
        # The feed names both by their staff label.
        assert _rows()[0].line.headline == (
            f"Made {mel.staff_label} lead of Clayfire Ceramics (replacing {kate.staff_label})"
        )

    def it_logs_set_and_clear_from_the_member_edit_page(admin_client: Client, mel: Member):
        guild = _guild("Clayfire Ceramics")
        admin_client.post(reverse("hub_admin_member_guild_lead_set", args=[mel.pk]), {"guild": guild.pk})
        admin_client.post(reverse("hub_admin_member_guild_lead_clear", args=[mel.pk, guild.pk]))
        assert _lines() == [
            "Made Melisande lead of Clayfire Ceramics · Felixar",
            "Removed Melisande as lead of Clayfire Ceramics · Felixar",
        ]

    def it_writes_nothing_for_the_sitting_lead_or_a_guild_with_none(felix: Member, mel: Member):
        guild = GuildFactory(name="Clayfire Ceramics", guild_lead=mel)
        guild.assign_lead(mel, changed_by=felix.user)
        _guild("Leadless Loom").clear_lead(changed_by=felix.user)
        assert _rows() == []

    def it_drops_the_replaced_name_once_that_member_is_gone(felix: Member, mel: Member):
        kate = _person("gonelead", "Katriona")
        guild = GuildFactory(name="Clayfire Ceramics", guild_lead=kate)
        guild.assign_lead(mel, changed_by=felix.user)
        [row] = _rows()
        row.payload = {**row.payload, "replaced_id": kate.pk + 1000}  # a member row since removed
        row.save(update_fields=["payload"])
        assert _lines() == ["Made Melisande lead of Clayfire Ceramics · Felixar"]


def describe_tour_guide_self_serve():
    def it_writes_exactly_one_row_worded_as_their_own_doing(mel: Member):
        from tours.setup import become_tour_guide

        assert become_tour_guide(mel) is True
        assert _lines() == ["Melisande made themselves a Tour Guide · Melisande"]
        assert not SiteActivity.objects.filter(kind=Kind.TOUR_GUIDE_SELF_SERVE).exists()


def describe_the_rows():
    def it_never_reads_system_or_not_recorded(felix: Member, mel: Member):
        mel.sync_admin_capabilities([Cap.REFUNDS], granted_by=felix.user)
        mel.become_instructor()
        assert {row.by for row in _rows()} == {felix.staff_label, mel.staff_label}

    def it_refuses_an_unknown_change(mel: Member):
        with pytest.raises(ValueError, match="Unknown permission change"):
            permission_grants.log_change(mel, Cap.REFUNDS, "toggled", by=None)

    def it_links_the_members_permissions_tab(felix: Member, mel: Member):
        mel.sync_admin_capabilities([Cap.REFUNDS], granted_by=felix.user)
        assert activity_message(_rows()[0]).endswith(
            f"{reverse('hub_admin_member_edit', args=[mel.pk])}?tab=permissions>)"
        )

    def it_names_a_permission_retired_since_the_row_was_written(felix: Member, mel: Member):
        mel.sync_admin_capabilities([Cap.REFUNDS], granted_by=felix.user)
        [row] = _rows()
        row.payload = {**row.payload, "grant": "sell_your_work"}  # retired by #1753
        row.save(update_fields=["payload"])
        assert _lines() == ["Granted Sell Your Work to Melisande · Felixar"]

    def it_leaves_other_member_rows_on_their_kind_label(mel: Member):
        row = SiteActivity.log(Kind.PROFILE_UPDATED, actor=mel.user, target=mel)
        assert row.line.headline == "Updated profile"
        assert mel.describe_activity_log(row).headline == "Updated profile"


def describe_the_discord_post():
    @respx.mock
    @pytest.mark.parametrize(
        ("enabled", "line"),
        [
            (True, "Granted Webmaster to Melisande · Felixar"),
            (False, "Removed Webmaster from Melisande · Felixar"),
        ],
    )
    def it_posts_one_line_for_each_kind_once_the_save_commits(
        enabled: bool, line: str, felix: Member, mel: Member, django_capture_on_commit_callbacks
    ):
        if not enabled:
            mel.set_admin_capability(Cap.WEBMASTER, True, granted_by=felix.user)
        config = SiteConfiguration.load()
        config.discord_activity_webhook_url = WEBHOOK
        config.save()
        route = respx.post(WEBHOOK).mock(return_value=httpx.Response(204))
        with django_capture_on_commit_callbacks(execute=True):
            mel.set_admin_capability(Cap.WEBMASTER, enabled, granted_by=felix.user)
        [call] = route.calls
        content = json.loads(call.request.content)["content"]
        link = f"{reverse('hub_admin_member_edit', args=[mel.pk])}?tab=permissions>)"
        assert content.startswith(f"{line} · [Link](<")
        assert content.endswith(link)
        assert "Quillwhistle" not in content


def describe_every_row_names_a_person():
    def it_names_a_superuser_with_no_member_record_on_the_teaching_toggle(client: Client, mel: Member):
        root = acting_admin(with_member=False)
        root.is_staff = root.is_superuser = True
        root.set_password(PASSWORD)
        root.save()
        client.login(username=root.username, password=PASSWORD)
        url = reverse("hub_admin_member_teaching", args=[mel.pk])
        client.post(url, {"action": "grant"})
        client.post(url, {"action": "revoke"})
        assert [row.actor for row in _rows()] == [root, root]
        assert {row.by for row in _rows()} == {root.email}

    def it_refuses_set_fog_role_from_an_admin_with_no_account(mel: Member):
        unlinked = MemberFactory(fog_role=Member.FogRole.ADMIN)
        with pytest.raises(PermissionError, match="no login account"):
            mel.set_fog_role(Member.FogRole.ADMIN, changed_by=unlinked)
        assert _rows() == []

    def it_refuses_self_serve_for_a_member_with_no_account():
        from tours.setup import become_tour_guide

        member = MemberFactory(status=Member.Status.ACTIVE)
        with pytest.raises(ValueError, match="no login account"):
            member.become_instructor()
        with pytest.raises(ValueError, match="no login account"):
            become_tour_guide(member)
        assert _rows() == []

    def it_refuses_a_command_run_by_an_unknown_email(mel: Member):
        GuildFactory(name="Unknown Loom")
        with pytest.raises(CommandError, match="No member found with email 'ghost-admin@example.com'"):
            call_command("set_guild_lead", guild="Unknown Loom", member=mel.primary_email, by="ghost-admin@example.com")


def describe_a_lead_always_reviews():
    def it_logs_nothing_when_a_leads_own_staff_row_switches(felix: Member, mel: Member):
        guild = GuildFactory(name="Leadwood Shop", guild_lead=mel)
        GuildStaffMembershipFactory(guild=guild, member=mel, role=GuildStaffMembership.Role.SECRETARY)
        guild.set_class_reviewer(mel, True, granted_by=felix.user)
        guild.set_class_reviewer(mel, False, granted_by=felix.user)
        assert _rows() == []

    def it_logs_only_the_staff_row_when_a_leads_reviewing_row_goes(felix: Member, mel: Member):
        guild = GuildFactory(name="Leadwood Shop", guild_lead=mel)
        staff = GuildStaffMembershipFactory(
            guild=guild, member=mel, role=GuildStaffMembership.Role.SECRETARY, can_review_classes=True
        )
        guild.remove_staff(staff, changed_by=felix.user)
        assert _lines() == ["Removed Melisande as Secretary of Leadwood Shop · Felixar"]


def describe_a_first_publish():
    def _teacher() -> Member:
        teacher = _person("pubteacher", "Pemberly")
        teacher.instructor_oriented_at = timezone.now()
        teacher.save(update_fields=["instructor_oriented_at"])
        return teacher

    def it_logs_the_page_completing_instructor_naming_the_publisher(felix: Member):
        teacher = _teacher()
        offering = ClassOfferingFactory(instructor=teacher)
        offering._stamp_published(felix.user)
        ClassOfferingFactory(instructor=teacher)._stamp_published(felix.user)  # the page exists: no second row
        assert _lines() == ["Granted Instructor to Pemberly · Felixar"]

    def it_writes_nothing_when_nobody_published():
        # Crediting the instructor would say they made themselves one, when a reviewer approved it.
        teacher = _teacher()
        ClassOfferingFactory(instructor=teacher)._stamp_published(None)
        assert _rows() == []


def describe_the_feed_page():
    def it_reads_replaced_leads_in_a_fixed_number_of_queries(admin_client: Client, felix: Member):
        def lead_change(n: int) -> None:
            old = _person(f"oldlead{n}", f"Oldlead{n}")
            guild = GuildFactory(name=f"Feed Guild {n}", guild_lead=old)
            guild.assign_lead(_person(f"newlead{n}", f"Newlead{n}"), changed_by=felix.user)

        def queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                response = admin_client.get(reverse("manage_activity"))
            assert response.status_code == 200
            return len(captured)

        lead_change(1)
        queries()  # the first request warms caches no row adds to
        one = queries()
        for n in (2, 3, 4):
            lead_change(n)
        content = admin_client.get(reverse("manage_activity")).content.decode()
        assert "(replacing Oldlead4" in content
        assert queries() == one
