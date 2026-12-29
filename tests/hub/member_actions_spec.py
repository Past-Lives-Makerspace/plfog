"""BDD specs for the standard member Actions menu (#1889).

The Member Directory, Manage Members and the guild page's Members tab offer the same options in the
same order. Who gets the menu, which member a viewer may open it for, which guild an option acts
for, and that the screens it opens take a member who does not follow the guild. Assertions anchor
on markup and factory strings (STANDARDS.md, section 8).
"""

from __future__ import annotations

import html
import json
import re

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core.models import SiteConfiguration
from membership.models import Member
from tests.membership.factories import (
    EquipmentFactory,
    GuildFactory,
    GuildMembershipFactory,
    GuildStaffMembershipFactory,
    MemberFactory,
    MembershipPlanFactory,
    OrientationRecordFactory,
    OrientationSlotFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

HX = {"HTTP_HX_REQUEST": "true"}
DIRECTORY = "hub_member_directory"


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, password="pass")
    member = user.member
    member.fog_role = fog_role
    member.status = Member.Status.ACTIVE
    member.save(update_fields=["fog_role", "status"])
    member.sync_user_permissions()
    client.force_login(user)
    return member


def _admin(client: Client) -> Member:
    return _login(client, "ma_admin", fog_role=Member.FogRole.ADMIN)


def _preview(client: Client, role: str) -> None:
    session = client.session
    session["view_as_role"] = role
    session.save()


def _olive(**extra: object) -> Member:
    fields: dict[str, object] = {
        "preferred_name": "Olive",
        "_pre_signup_email": "olive@example.com",
        "show_in_directory": True,
        **extra,
    }
    return MemberFactory(**fields)


def _menu_url(member: Member) -> str:
    return reverse("hub_member_actions", args=[member.pk])


def _menu(client: Client, member: Member) -> str:
    response = client.get(_menu_url(member), **HX)
    assert response.status_code == 200
    return response.content.decode()


def _labels(markup: str) -> list[str]:
    """The menu's items in order, by the words a person reads."""
    items = re.findall(r'<(?:a|button|span)[^>]*role="menuitem".*?>([^<>]*)</(?:a|button|span)>', markup, re.S)
    return [html.unescape(item).strip() for item in items]


def _roster_menu(client: Client, guild, name: str = "Olive") -> str:
    page = client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()
    return page.split(f'aria-label="Actions for {name}"', 1)[1].split("</tr>", 1)[0]


def _offered(markup: str, key: str) -> list[int]:
    """The guilds a choice button carries for the Pick a Guild modal."""
    raw = re.search(rf'data-testid="member-action-{key}" data-guilds="([^"]*)"', markup)
    assert raw is not None
    return [guild["pk"] for guild in json.loads(html.unescape(raw.group(1)))]


def describe_the_same_options_everywhere():
    def it_lists_the_same_options_in_the_same_order_for_a_lead_on_the_guild_page_and_the_directory(client: Client):
        lead = _login(client, "ma_same_lead")
        guild = GuildFactory(guild_lead=lead)
        bed = OrientationTypeFactory(guild=guild, name="Bed Basics")
        olive = _olive()
        GuildMembershipFactory(guild=guild, member=olive)
        assert (
            _labels(_roster_menu(client, guild))
            == _labels(_menu(client, olive))
            == [
                "Email",
                "Mark Oriented",
                "Book an Orientation",
                "Assign Cubby",
                "Add to Staff",
                "Approve to Teach",
                "Fine Member",
            ]
        )
        OrientationRecordFactory(member=olive, orientation_type=bed)
        guild.approved_teachers.add(olive)
        assert (
            _labels(_roster_menu(client, guild))
            == _labels(_menu(client, olive))
            == [
                "Email",
                "Mark Oriented",
                "Book an Orientation",
                "Remove Orientation",
                "Assign Cubby",
                "Add to Staff",
                "Remove from Teachers",
                "Fine Member",
            ]
        )

    def it_gives_an_admin_the_same_menu_on_all_three_ending_with_edit_member(client: Client):
        _admin(client)
        guild = GuildFactory()
        OrientationTypeFactory(guild=guild)
        olive = _olive()
        GuildMembershipFactory(guild=guild, member=olive)
        assert (
            _labels(_roster_menu(client, guild))
            == _labels(_menu(client, olive))
            == [
                "Email",
                "Mark Oriented",
                "Book an Orientation",
                "Assign Cubby",
                "Add to Staff",
                "Approve to Teach",
                "Fine Member",
                "Edit Member",
            ]
        )
        for page in (reverse(DIRECTORY), reverse("hub_admin_members")):
            assert f"plRowMenu('{_menu_url(olive)}')" in client.get(page).content.decode()

    def it_leaves_mark_oriented_out_for_a_guild_with_no_orientation(client: Client):
        lead = _login(client, "ma_untyped_lead")
        guild = GuildFactory(guild_lead=lead)
        olive = _olive()
        GuildMembershipFactory(guild=guild, member=olive)
        assert "Mark Oriented" not in _labels(_menu(client, olive))
        assert "Mark Oriented" not in _labels(_roster_menu(client, guild))

    def it_says_so_when_there_is_no_email_on_file(client: Client):
        _admin(client)
        assert _labels(_menu(client, _olive(_pre_signup_email="")))[0] == "No email on file"


def describe_the_pages():
    def it_replaces_the_edit_buttons_with_one_menu_per_member(client: Client):
        _admin(client)
        olive = _olive()
        edit = reverse("hub_admin_member_edit", args=[olive.pk])
        for page in (reverse(DIRECTORY), reverse("hub_admin_members")):
            body = client.get(page).content.decode()
            assert body.count(f"plRowMenu('{_menu_url(olive)}')") == 1
            assert f'href="{edit}"' not in body
            assert body.count("window.plRowMenu = function") == 1
            assert body.count('data-testid="member-guild-form"') == 1
        assert ">Actions</th>" in body and ">Edit</th>" not in body

    def it_gives_a_user_with_no_member_record_email_and_edit_only(client: Client):
        _admin(client)
        user = User.objects.create_user(username="ma_plain_user", email="plain@example.com")
        Member.objects.filter(user=user).delete()
        user = User.objects.get(pk=user.pk)
        body = client.get(reverse("hub_admin_members")).content.decode()
        menu = body.split('aria-label="Actions for ma_plain_user"', 1)[1].split("</tr>", 1)[0]
        assert _labels(menu)[1:] == ["Edit"]
        assert _labels(menu)[0] in ("Email", "No email on file")
        assert f'href="{reverse("hub_admin_user_edit", args=[user.pk])}"' in menu
        assert "pl-row-menu__divider" not in menu

    def it_hides_the_column_on_manage_members_while_previewing_a_lower_role(client: Client):
        _admin(client)
        _preview(client, "member")
        olive = _olive()
        body = client.get(reverse("hub_admin_members")).content.decode()
        assert _menu_url(olive) not in body
        assert ">Actions</th>" not in body


def describe_who_sees_it_on_the_directory():
    def it_shows_for_a_lead_and_for_guild_staff(client: Client):
        olive = _olive()
        GuildFactory(guild_lead=_login(client, "ma_dir_lead"))
        assert _menu_url(olive) in client.get(reverse(DIRECTORY)).content.decode()
        GuildStaffMembershipFactory(guild=GuildFactory(), member=_login(client, "ma_dir_staff"))
        assert _menu_url(olive) in client.get(reverse(DIRECTORY)).content.decode()

    def it_shows_nothing_to_a_plain_member_or_a_signed_out_visitor_and_refuses_them_the_menu(client: Client):
        SiteConfiguration.objects.update_or_create(pk=1, defaults={"member_directory_public": True})
        olive = _olive()
        response = client.get(reverse(DIRECTORY))
        assert response.status_code == 200
        assert "Olive" in response.content.decode() and "plRowMenu(" not in response.content.decode()
        assert client.get(_menu_url(olive), **HX).status_code == 302
        _login(client, "ma_dir_plain")
        body = client.get(reverse(DIRECTORY)).content.decode()
        assert "Olive" in body and "plRowMenu(" not in body and "member-guild-form" not in body
        assert client.get(_menu_url(olive), **HX).status_code == 403

    def it_shows_an_admin_previewing_as_a_member_what_that_member_sees(client: Client):
        admin = _admin(client)
        olive = _olive()
        _preview(client, "member")
        assert "plRowMenu(" not in client.get(reverse(DIRECTORY)).content.decode()
        assert client.get(_menu_url(olive), **HX).status_code == 403
        guild = GuildFactory(guild_lead=admin)
        GuildMembershipFactory(guild=guild, member=olive)
        assert "Edit Member" not in _labels(_menu(client, olive))
        assert "Edit Member" not in _labels(_roster_menu(client, guild))


def describe_which_members():
    def it_shows_a_hidden_email_in_the_menu_and_never_on_the_page(client: Client):
        olive = _olive(directory_visibility={"email": False})
        GuildFactory(guild_lead=_login(client, "ma_email_lead"))
        assert 'href="mailto:olive@example.com"' in _menu(client, olive)
        assert "olive@example.com" not in client.get(reverse(DIRECTORY)).content.decode()
        _login(client, "ma_email_plain")
        assert "olive@example.com" not in client.get(reverse(DIRECTORY)).content.decode()

    def it_404s_a_lead_for_a_member_hidden_from_the_directory_until_they_follow_the_guild(client: Client):
        guild = GuildFactory(guild_lead=_login(client, "ma_reach_lead"))
        hidden = _olive(show_in_directory=False)
        choice = reverse("hub_member_action_guild", args=[hidden.pk, "cubby"])
        assert client.get(_menu_url(hidden), **HX).status_code == 404
        assert client.get(choice, {"guild": guild.pk}).status_code == 404
        GuildMembershipFactory(guild=guild, member=hidden)
        assert "Email" in _labels(_menu(client, hidden))

    def it_opens_any_member_for_an_admin(client: Client):
        _admin(client)
        former = _olive(show_in_directory=False, status=Member.Status.FORMER)
        assert "Edit Member" in _labels(_menu(client, former))

    def it_lands_on_the_directory_when_opened_as_a_page_and_is_never_cached(client: Client):
        _admin(client)
        olive = _olive()
        response = client.get(_menu_url(olive))
        assert response.status_code == 302 and response["Location"] == reverse(DIRECTORY)
        assert "no-store" in client.get(_menu_url(olive), **HX)["Cache-Control"]
        assert mail.outbox == []


def describe_the_guild_choice():
    def it_links_straight_to_the_screen_for_a_viewer_who_runs_one_guild(client: Client):
        guild = GuildFactory(guild_lead=_login(client, "ma_one_lead"))
        OrientationTypeFactory(guild=guild)
        olive = _olive()
        menu = html.unescape(_menu(client, olive))
        settings = reverse("hub_guild_edit", args=[guild.pk])
        for url in (
            f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=members&member={olive.pk}",
            f"{reverse('hub_orientations')}?view=bookings&guild={guild.pk}&member={olive.pk}",
            f"{reverse('hub_guild_cubbies_rentals', args=[guild.pk])}?member={olive.pk}",
            f"{settings}?tab=staff&member={olive.pk}",
            f"{settings}?tab=teachers&member={olive.pk}",
        ):
            assert f'href="{url}"' in menu
        assert "data-guilds" not in menu

    def it_offers_only_the_guilds_the_viewer_runs_and_the_option_fits(client: Client):
        lead = _login(client, "ma_two_lead")
        typed, untyped = GuildFactory(guild_lead=lead, name="Aaa"), GuildFactory(guild_lead=lead, name="Bbb")
        GuildFactory(name="Elsewhere")
        OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=typed))
        olive = _olive()
        untyped.approved_teachers.add(olive)
        menu = _menu(client, olive)
        assert _offered(menu, "book") == _offered(menu, "cubby") == _offered(menu, "staff") == [typed.pk, untyped.pk]
        assert f"?tab=members&amp;member={olive.pk}" in menu  # only one guild has an orientation to mark
        assert f"{reverse('hub_guild_edit', args=[typed.pk])}?tab=teachers" in menu
        assert "Remove from Teachers: Bbb" in _labels(menu)

    def it_opens_the_picked_guilds_screen_and_403s_a_guild_the_viewer_does_not_run(client: Client):
        lead = _login(client, "ma_pick_lead")
        guild, other = GuildFactory(guild_lead=lead), GuildFactory()
        olive = _olive()
        url = reverse("hub_member_action_guild", args=[olive.pk, "staff"])
        response = client.get(url, {"guild": guild.pk})
        assert response["Location"] == f"{reverse('hub_guild_edit', args=[guild.pk])}?tab=staff&member={olive.pk}"
        assert client.get(url, {"guild": other.pk}).status_code == 403
        assert client.get(url).status_code == 404
        unknown = reverse("hub_member_action_guild", args=[olive.pk, "fire"])
        assert client.get(unknown, {"guild": guild.pk}).status_code == 404
        for bad in ("²", "9" * 5000, "x"):
            assert client.get(url, {"guild": bad}).status_code == 404
        _login(client, "ma_pick_plain")
        assert client.get(url, {"guild": guild.pk}).status_code == 403


def describe_fine_member():
    @pytest.mark.parametrize("role", ["co_lead", "secretary", "treasurer"])
    def it_opens_the_form_with_the_member_picked_and_the_guild_on_its_own_page(client: Client, role):
        guild = GuildFactory()
        GuildStaffMembershipFactory(guild=guild, member=_login(client, f"ma_fine_{role}"), role=role)
        olive = _olive()
        GuildMembershipFactory(guild=guild, member=olive)
        form = reverse("hub_fine_new")
        assert f'href="{form}?member={olive.pk}"' in _menu(client, olive)
        on_the_guild = html.unescape(_roster_menu(client, guild))
        assert f'href="{form}?member={olive.pk}&guild={guild.pk}"' in on_the_guild
        opened = client.get(form, {"member": olive.pk, "guild": guild.pk}).context["form"]
        assert (opened["member"].value(), opened["guild"].value()) == (olive.pk, str(guild.pk))

    def it_is_a_link_and_never_pick_a_guild_for_several_guilds(client: Client):
        lead = _login(client, "ma_fine_two")
        GuildFactory(guild_lead=lead), GuildFactory(guild_lead=lead)
        olive = _olive()
        assert f'href="{reverse("hub_fine_new")}?member={olive.pk}"' in _menu(client, olive)
        refused = reverse("hub_member_action_guild", args=[olive.pk, "fine"])
        assert client.get(refused, {"guild": lead.led_guilds.first().pk}).status_code == 404

    def it_is_not_an_orientors_nor_a_custom_titles_and_not_for_a_guild_they_only_orient_for(client: Client):
        olive, guild = _olive(), GuildFactory()
        GuildMembershipFactory(guild=guild, member=olive)
        orientor = _login(client, "ma_fine_orientor")
        GuildStaffMembershipFactory(guild=guild, member=orientor, role="orienter")
        assert "Fine Member" not in _labels(_menu(client, olive))
        assert "Fine Member" not in _labels(_roster_menu(client, guild))
        # A Treasurer elsewhere may fine there: on the directory, and still not on this guild's page.
        GuildStaffMembershipFactory(guild=GuildFactory(), member=orientor, role="treasurer")
        assert "Fine Member" in _labels(_menu(client, olive))
        assert "Fine Member" not in _labels(_roster_menu(client, guild))

    def it_follows_an_admins_preview(client: Client):
        admin, olive = _admin(client), _olive()
        GuildStaffMembershipFactory(guild=GuildFactory(), member=admin, role="orienter")
        assert "Fine Member" in _labels(_menu(client, olive))
        _preview(client, "member")
        assert "Fine Member" not in _labels(_menu(client, olive))

    def it_leaves_out_the_viewer_and_anyone_not_an_active_member(client: Client):
        admin = _admin(client)
        guild = GuildFactory()
        GuildMembershipFactory(guild=guild, member=admin)
        former = _olive(status=Member.Status.FORMER)
        GuildMembershipFactory(guild=guild, member=former)
        for member in (admin, former):
            assert "Fine Member" not in _labels(_menu(client, member))
        assert "Fine Member" not in client.get(reverse("hub_guild_detail", args=[guild.slug])).content.decode()

    def it_asks_who_may_fine_once_for_the_whole_roster(client: Client):
        guild = GuildFactory(guild_lead=_login(client, "ma_fine_count"))
        url = reverse("hub_guild_detail", args=[guild.slug])

        def _queries() -> int:
            with CaptureQueriesContext(connection) as queries:
                client.get(url)
            return len(queries)

        GuildMembershipFactory(guild=guild, member=_olive())
        client.get(url)
        few = _queries()
        for number in range(3):
            GuildMembershipFactory(guild=guild, member=_olive(_pre_signup_email=f"o{number}@example.com"))
        assert _queries() == few


def describe_the_removals():
    def it_offers_a_confirmed_removal_only_for_what_the_viewers_guilds_hold(client: Client):
        lead = _login(client, "ma_rm_lead")
        guild, second = GuildFactory(guild_lead=lead, name="Aaa"), GuildFactory(guild_lead=lead, name="Bbb")
        elsewhere = GuildFactory()
        olive = _olive()
        elsewhere.approved_teachers.add(olive)
        OrientationRecordFactory(member=olive, orientation_type=OrientationTypeFactory(guild=elsewhere))
        assert not [label for label in _labels(_menu(client, olive)) if label.startswith("Remove")]

        own = OrientationRecordFactory(member=olive, orientation_type=OrientationTypeFactory(guild=guild, name="Bed"))
        assert "Remove Orientation" in _labels(_menu(client, olive))
        tool = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=second), name="Tiller")
        tooled = OrientationRecordFactory(member=olive, orientation_type=tool)
        menu = _menu(client, olive)
        assert [label for label in _labels(menu) if label.startswith("Remove")] == [
            "Remove Orientation: Bed (Aaa)",
            "Remove Orientation: Tiller (Bbb)",
        ]
        for owner, record in ((guild, own), (second, tooled)):
            assert f"$dispatch('open-confirm', 'gm-remove-record-{record.pk}')" in menu
            action = reverse("hub_guild_orientation_record_remove", args=[owner.pk, record.pk])
            assert f'action="{action}"' in menu
            assert client.post(action).status_code == 302


def describe_screens_for_a_member_who_does_not_follow():
    def it_opens_each_one_with_the_member_already_picked(client: Client):
        guild = GuildFactory(guild_lead=_login(client, "ma_screen_lead"))
        bed = OrientationTypeFactory(guild=guild)
        OrientationSlotFactory(guild=guild, orientation_type=bed)
        olive = _olive()
        picked = f'<option value="{olive.pk}" selected'
        typed_in = f'name="member" value="{olive.staff_label}"'

        page = client.get(reverse("hub_guild_detail", args=[guild.slug]), {"tab": "members", "member": olive.pk})
        assert page.context["mark_oriented_member"] == olive
        assert f"{{members: [{{pk: '{olive.pk}', name: 'Olive'}}]}}" in page.content.decode()
        assert 'data-testid="mark-oriented-form"' in page.content.decode()  # nobody follows this guild

        page = client.get(reverse("hub_orientations"), {"view": "bookings", "guild": guild.pk, "member": olive.pk})
        assert "data-add-member-preselected" in page.content.decode() and typed_in in page.content.decode()

        page = client.get(reverse("hub_guild_cubbies_rentals", args=[guild.pk]), {"member": olive.pk})
        assert page.context["open_assign_modal"] is True
        assert "Olive" in page.context["assign_form"].initial["member"]

        page = client.get(reverse("hub_guild_edit", args=[guild.pk]), {"tab": "staff", "member": olive.pk})
        assert page.content.decode().count(picked) == 2  # Add to Staff and Approve to Teach

    def it_ignores_a_member_a_lead_cannot_find(client: Client):
        guild = GuildFactory(guild_lead=_login(client, "ma_screen_hidden_lead"))
        OrientationTypeFactory(guild=guild)
        hidden = _olive(show_in_directory=False)
        page = client.get(reverse("hub_guild_detail", args=[guild.slug]), {"tab": "members", "member": hidden.pk})
        assert page.context["mark_oriented_member"] is None
        assert "Olive" not in page.content.decode()


def describe_the_directorys_queries():
    @pytest.mark.parametrize("role", [Member.FogRole.ADMIN, Member.FogRole.MEMBER])
    def it_costs_the_same_for_3_members_and_30_with_the_menu_on(client: Client, role: str):
        GuildFactory(guild_lead=_login(client, "ma_queries", fog_role=role))

        def queries() -> int:
            client.get(reverse(DIRECTORY))  # warm per-session reads
            with CaptureQueriesContext(connection) as captured:
                assert b"plRowMenu(" in client.get(reverse(DIRECTORY)).content
            return len(captured)

        MemberFactory.create_batch(3, show_in_directory=True)
        few = queries()
        MemberFactory.create_batch(27, show_in_directory=True)
        assert queries() == few

    def it_costs_a_menu_the_same_however_many_guilds(client: Client):
        _admin(client)
        olive = _olive()

        def queries() -> int:
            _menu(client, olive)
            with CaptureQueriesContext(connection) as captured:
                _menu(client, olive)
            return len(captured)

        OrientationRecordFactory(member=olive, orientation_type=OrientationTypeFactory(guild=GuildFactory()))
        few = queries()
        for _ in range(5):
            tool = OrientationTypeFactory(guild=None, equipment=EquipmentFactory(guild=GuildFactory()))
            OrientationRecordFactory(member=olive, orientation_type=tool)
        assert queries() == few

    def it_costs_manage_members_the_same_for_3_members_and_30(client: Client):
        _admin(client)

        def queries() -> int:
            client.get(reverse("hub_admin_members"))
            with CaptureQueriesContext(connection) as captured:
                assert b"plRowMenu(" in client.get(reverse("hub_admin_members")).content
            return len(captured)

        MemberFactory.create_batch(3)
        few = queries()
        MemberFactory.create_batch(27)
        assert queries() == few


def describe_a_member_link_that_is_not_a_number():
    @pytest.mark.parametrize("raw", ["²", "9" * 5000, "x", ""])
    def it_opens_the_screen_with_nobody_picked(client: Client, raw: str):
        guild = GuildFactory(guild_lead=_login(client, "ma_bad_link"))
        OrientationTypeFactory(guild=guild)
        for url in (reverse("hub_guild_detail", args=[guild.slug]), reverse("hub_guild_edit", args=[guild.pk])):
            assert client.get(url, {"tab": "members", "member": raw}).status_code == 200


def describe_the_icons():
    def it_draws_one_beside_every_option(client: Client):
        lead = _login(client, "ma_icon_lead")
        guild = GuildFactory(guild_lead=lead, name="Wood Shop")
        olive = _olive()
        OrientationRecordFactory(member=olive, orientation_type=OrientationTypeFactory(guild=guild))
        menu = _menu(client, olive)
        items = re.findall(r'<(?:a|button)[^>]*role="menuitem".*?</(?:a|button)>', menu, re.S)
        assert len(items) == len(_labels(menu)) == 8
        assert all(item.count("pl-row-menu__icon") == 1 for item in items)
        assert all(re.search(r"<(?:path|rect|circle)|<img", item) for item in items)

    def it_gives_add_to_staff_the_guilds_logo_when_it_is_for_one_guild(client: Client):
        lead = _login(client, "ma_logo_lead")
        GuildFactory(guild_lead=lead, name="Wood Shop")
        olive = _olive()
        assert "img/guild_logos/woodworking_color.svg" in _menu(client, olive)
        GuildFactory(guild_lead=lead, name="Glass Guild")
        assert "img/guild_logos/" not in _menu(client, olive)  # which guild is picked next

    def it_draws_a_shield_for_a_guild_with_no_logo(client: Client):
        GuildFactory(guild_lead=_login(client, "ma_no_logo_lead"), name="Knitters")
        menu = _menu(client, _olive())
        assert "img/guild_logos/" not in menu
        assert "Add to Staff" in _labels(menu)
