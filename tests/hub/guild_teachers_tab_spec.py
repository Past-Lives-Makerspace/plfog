"""BDD specs for Guild Settings' Teachers tab and the guild page's Teach a Class button (#1677).

The tab holds the "Only approved teachers" switch and its message (one self saving form) and the
approved teachers list (Add and a confirmed Remove), gated like the rest of Guild Settings. With the
switch on, Teach a Class on the guild page opens the guild's message for anyone not approved.
"""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from membership.models import DEFAULT_TEACHER_REQUEST_MESSAGE, Member
from tests.hub._markup import assert_autosave_forms_have_no_submit
from tests.membership.factories import GuildFactory, GuildStaffMembershipFactory, MemberFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db

AUTOSAVE = {"HTTP_X_AUTOSAVE": "1"}


def _user(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> User:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.save(update_fields=["fog_role"])
    member.sync_user_permissions()
    return user


def _signed_in(client: Client, username: str, **kwargs: str) -> User:
    user = _user(username, **kwargs)
    client.login(username=username, password="pass")
    return user


def _lead(client: Client, username: str):
    user = _signed_in(client, username)
    return user, GuildFactory(guild_lead=user.member)


def _settings(client: Client, guild) -> str:
    response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
    assert response.status_code == 200
    return response.content.decode()


def _form(content: str, url_name: str, guild) -> str:
    action = re.escape(reverse(url_name, args=[guild.pk]))
    match = re.search(rf'<form[^>]*action="{action}"[^>]*>.*?</form>', content, re.S)
    assert match is not None
    return match.group(0)


def describe_the_tab():
    def it_shows_the_tab_with_a_self_saving_switch_and_message(client: Client):
        _user_obj, guild = _lead(client, "tt_tab")
        content = _settings(client, guild)
        assert ">Teachers</button>" in content and "data-teachers-tab" in content
        form = _form(content, "hub_guild_teachers_settings_save", guild)
        assert "data-autosave" in form.split(">", 1)[0]
        assert 'name="teachers_approved_only"' in form
        assert "Only approved teachers can teach for this guild" in form
        assert DEFAULT_TEACHER_REQUEST_MESSAGE in form
        assert_autosave_forms_have_no_submit(content)

    def it_shows_the_empty_state(client: Client):
        _user_obj, guild = _lead(client, "tt_empty")
        assert "data-approved-teachers-empty" in _settings(client, guild)

    def it_lists_each_teacher_with_a_confirmed_remove(client: Client):
        _user_obj, guild = _lead(client, "tt_list")
        teacher = MemberFactory(full_legal_name="Qzx Potter")
        guild.approved_teachers.add(teacher)
        content = _settings(client, guild)
        assert f'data-approved-teacher="{teacher.pk}"' in content
        assert "Qzx Potter" in content
        assert "Has not unlocked teaching yet" in content
        assert "data-approved-teachers-empty" not in content
        assert reverse("hub_guild_approved_teacher_remove", args=[guild.pk, teacher.pk]) in content
        assert f"del-teacher-{teacher.pk}" in content
        assert content.count('id="id_member"') == 1
        assert 'id="id_teacher_member"' in content

    def it_opens_for_staff_and_admins(client: Client):
        guild = GuildFactory()
        staff = _signed_in(client, "tt_staff")
        GuildStaffMembershipFactory(guild=guild, member=staff.member)
        assert "data-teachers-tab" in _settings(client, guild)
        _signed_in(client, "tt_admin", fog_role=Member.FogRole.ADMIN)
        assert "data-teachers-tab" in _settings(client, guild)


def describe_saving_the_switch():
    def it_autosaves_the_switch_and_message(client: Client):
        _user_obj, guild = _lead(client, "tt_save")
        url = reverse("hub_guild_teachers_settings_save", args=[guild.pk])
        response = client.post(url, {"teachers_approved_only": "on", "teacher_request_message": "Ask Qzx."}, **AUTOSAVE)
        assert response.status_code == 200
        guild.refresh_from_db()
        assert guild.teachers_approved_only is True
        assert guild.teacher_request_message == "Ask Qzx."

    def it_lands_on_the_tab_without_autosave(client: Client):
        _user_obj, guild = _lead(client, "tt_plain")
        response = client.post(reverse("hub_guild_teachers_settings_save", args=[guild.pk]), {})
        assert response.status_code == 302
        assert response.url.endswith("?tab=teachers")
        guild.refresh_from_db()
        assert guild.teachers_approved_only is False

    def it_refuses_a_message_over_500_characters(client: Client):
        _user_obj, guild = _lead(client, "tt_long")
        url = reverse("hub_guild_teachers_settings_save", args=[guild.pk])
        assert client.post(url, {"teacher_request_message": "x" * 501}, **AUTOSAVE).status_code == 422
        response = client.post(url, {"teacher_request_message": "x" * 501})
        assert response.status_code == 200
        assert response.context["active_tab"] == "teachers"
        guild.refresh_from_db()
        assert guild.teacher_request_message == DEFAULT_TEACHER_REQUEST_MESSAGE

    def it_refuses_someone_who_cannot_edit_the_guild(client: Client):
        guild = GuildFactory()
        _signed_in(client, "tt_out")
        url = reverse("hub_guild_teachers_settings_save", args=[guild.pk])
        assert client.post(url, {"teachers_approved_only": "on"}).status_code == 403
        guild.refresh_from_db()
        assert guild.teachers_approved_only is False


def describe_the_list_endpoints():
    def it_adds_a_member(client: Client):
        _user_obj, guild = _lead(client, "tt_add")
        teacher = MemberFactory()
        response = client.post(reverse("hub_guild_approved_teacher_add", args=[guild.pk]), {"member": teacher.pk})
        assert response.status_code == 302
        assert response.url.endswith("?tab=teachers")
        assert list(guild.approved_teachers.all()) == [teacher]

    def it_rerenders_a_bad_add_on_the_tab(client: Client):
        _user_obj, guild = _lead(client, "tt_bad")
        response = client.post(reverse("hub_guild_approved_teacher_add", args=[guild.pk]), {"member": ""})
        assert response.status_code == 200
        assert response.context["active_tab"] == "teachers"
        assert response.context["approved_teacher_add_form"].errors

    def it_does_not_offer_someone_already_listed(client: Client):
        _user_obj, guild = _lead(client, "tt_offer")
        teacher = MemberFactory()
        guild.approved_teachers.add(teacher)
        response = client.get(reverse("hub_guild_edit", args=[guild.pk]))
        assert teacher not in response.context["approved_teacher_add_form"].fields["member"].queryset

    def it_removes_a_member(client: Client):
        _user_obj, guild = _lead(client, "tt_remove")
        teacher = MemberFactory()
        guild.approved_teachers.add(teacher)
        url = reverse("hub_guild_approved_teacher_remove", args=[guild.pk, teacher.pk])
        assert client.post(url).status_code == 302
        assert not guild.approved_teachers.exists()

    def it_404s_a_member_not_on_this_guilds_list(client: Client):
        _user_obj, guild = _lead(client, "tt_other")
        teacher = MemberFactory()
        GuildFactory().approved_teachers.add(teacher)
        url = reverse("hub_guild_approved_teacher_remove", args=[guild.pk, teacher.pk])
        assert client.post(url).status_code == 404

    def it_refuses_someone_who_cannot_edit_the_guild(client: Client):
        guild = GuildFactory()
        teacher = MemberFactory()
        guild.approved_teachers.add(teacher)
        _signed_in(client, "tt_stranger")
        add = reverse("hub_guild_approved_teacher_add", args=[guild.pk])
        remove = reverse("hub_guild_approved_teacher_remove", args=[guild.pk, teacher.pk])
        assert client.post(add, {"member": MemberFactory().pk}).status_code == 403
        assert client.post(remove).status_code == 403
        assert list(guild.approved_teachers.all()) == [teacher]


def _guild_page(client: Client, guild) -> str:
    response = client.get(reverse("hub_guild_detail", args=[guild.slug]))
    assert response.status_code == 200
    return response.content.decode()


def describe_the_guild_page_button():
    def it_links_to_the_class_form_while_the_switch_is_off(client: Client):
        guild = GuildFactory()
        _signed_in(client, "tt_off")
        content = _guild_page(client, guild)
        assert reverse("classes:teach_class_create") in content
        assert "data-teach-locked" not in content

    def it_shows_the_guilds_message_to_someone_not_approved(client: Client):
        guild = GuildFactory(teachers_approved_only=True, teacher_request_message="Ask Qzx in the studio.")
        _signed_in(client, "tt_locked")
        content = _guild_page(client, guild)
        assert reverse("classes:teach_class_create") not in content
        assert "$dispatch('open-modal', 'teach-locked')" in content
        assert 'id="teach-locked-body"' in content
        assert "Ask Qzx in the studio." in content

    def it_links_an_approved_teacher_to_the_class_form(client: Client):
        guild = GuildFactory(teachers_approved_only=True)
        user = _signed_in(client, "tt_ok")
        guild.approved_teachers.add(user.member)
        content = _guild_page(client, guild)
        assert reverse("classes:teach_class_create") in content
        assert "data-teach-locked" not in content

    def it_links_the_guilds_staff_and_admins_to_the_class_form(client: Client):
        guild = GuildFactory(teachers_approved_only=True)
        staff = _signed_in(client, "tt_staffpage")
        GuildStaffMembershipFactory(guild=guild, member=staff.member)
        assert "data-teach-locked" not in _guild_page(client, guild)
        _signed_in(client, "tt_adminpage", fog_role=Member.FogRole.ADMIN)
        assert "data-teach-locked" not in _guild_page(client, guild)

    def it_shows_an_admin_previewing_as_a_member_what_that_member_sees(client: Client):
        guild = GuildFactory(teachers_approved_only=True)
        _signed_in(client, "tt_preview", fog_role=Member.FogRole.ADMIN)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        assert "data-teach-locked" in _guild_page(client, guild)
