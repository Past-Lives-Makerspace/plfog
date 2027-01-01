"""BDD specs for rooms and who can reserve them, on the pages (#1952, part 1).

The Who Can Reserve tab and its Approved Members card, crafted POSTs included; what someone left out sees on
the item, the Reservations page and the guild page; Reserves the whole location on the add and edit forms; and
the Site Settings field that names the approving guild.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from core.models import SiteActivity, SiteConfiguration
from membership.models import AdminCapability, Equipment, EquipmentReservation, Guild, Member
from tests.hub.equipment_ways import ways_data
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
)

pytestmark = pytest.mark.django_db

Cap = AdminCapability.Capability
Access = Equipment.ReserveAccess


def _person(username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="pass")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.fog_role = fog_role
    member.full_legal_name = f"{username.title()} Mosswick"
    member.save()
    member.sync_user_permissions()
    return member


def _login(client: Client, username: str, *, fog_role: str = Member.FogRole.MEMBER) -> Member:
    member = _person(username, fog_role=fog_role)
    client.login(username=username, password="pass")
    return member


def _slot() -> datetime:
    return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=2), time(10)))


def _room(access: str = Access.APPROVED, **fields: Any) -> Equipment:
    fields.setdefault("guild", GuildFactory(name="Quillwork Guild"))
    room = EquipmentFactory(name="Quillwork Hall", kind=Equipment.Kind.ROOM, who_can_reserve=access, **fields)
    EquipmentHoursFactory(equipment=room, weekday=_slot().weekday(), start_time=time(9), end_time=time(17))
    return room


def _staff_of(guild: Guild | None, member: Member) -> Member:
    GuildStaffMembershipFactory(guild=guild, member=member)
    return member


def _name_approver(guild: Guild | None) -> None:
    config = SiteConfiguration.load()
    config.reservation_approver_guild = guild
    config.save()


def _detail(client: Client, room: Equipment) -> str:
    day = timezone.localtime(_slot()).date().isoformat()
    return client.get(reverse("hub_equipment_detail", args=[room.slug]), {"day": day}).content.decode()


def _tab(client: Client, room: Equipment) -> Any:
    return client.get(reverse("hub_equipment_manage", args=[room.slug]), {"tab": "access"})


def _reserve(client: Client, room: Equipment) -> Any:
    return client.post(
        reverse("hub_equipment_reserve", args=[room.slug]),
        {"starts_at": _slot().isoformat(), "duration_minutes": "60"},
    )


def describe_someone_who_may_not_reserve():
    def it_sees_the_room_its_schedule_and_one_line_and_no_form(client: Client):
        _login(client, "left_out")
        content = _detail(client, _room())
        assert "data-equip-not-allowed" in content
        assert "Only guild leads and staff, and approved members, can reserve this." in content
        assert "pl-equip-timeline" in content
        assert 'id="equip-reserve-form"' not in content

    def it_is_not_asked_to_agree_to_the_usage_agreement(client: Client):
        _login(client, "left_out")
        content = _detail(client, _room(usage_agreement_text="Sweep up after."))
        assert "data-equip-agree-prompt" not in content

    def it_keeps_the_schedule_fragment_free_of_the_form(client: Client):
        _login(client, "left_out")
        content = client.get(reverse("hub_equipment_schedule", args=[_room().slug])).content.decode()
        assert "pl-equip-strip" in content
        assert 'id="equip-reserve-form"' not in content

    def it_refuses_a_crafted_post_on_a_free_room(client: Client):
        _login(client, "left_out")
        room = _room(Access.OWNING_GUILD)
        response = _reserve(client, room)
        assert "Only the Quillwork Guild" in response["HX-Trigger"]
        assert not EquipmentReservation.objects.exists()

    def it_refuses_a_crafted_post_on_a_paid_room(client: Client):
        _login(client, "left_out")
        room = _room(pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=2500)
        with patch("billing.stripe_utils.create_checkout_session") as checkout:
            response = _reserve(client, room)
        assert "approved members, can reserve this" in response["HX-Trigger"]
        checkout.assert_not_called()
        assert not EquipmentReservation.objects.exists()

    def it_refuses_an_admin_previewing_as_a_member(client: Client):
        _login(client, "previewer", fog_role=Member.FogRole.ADMIN)
        session = client.session
        session["view_as_role"] = "member"
        session.save()
        room = _room()
        assert "data-equip-not-allowed" in _detail(client, room)
        assert "approved members, can reserve this" in _reserve(client, room)["HX-Trigger"]
        assert not EquipmentReservation.objects.exists()

    def it_reads_the_limited_badge_on_the_reservations_and_guild_pages(client: Client):
        _login(client, "left_out")
        room = _room(guild=GuildFactory(name="Quillwork Guild", show_reservations_tab=True))
        for url in (reverse("hub_equipment_index"), reverse("hub_guild_detail", args=[room.guild.slug])):
            content = client.get(url).content.decode()
            assert "Quillwork Hall" in content
            assert "data-equip-card-not-allowed" in content

    def it_reads_the_wiki_line(client: Client):
        from tests.membership.factories import WikiPageFactory

        room = _room()
        block = WikiPageFactory(equipment=room).official_block_context(_person("reader"))
        assert block["access_line"] == "Only some members can reserve this. Its page says who."


def describe_someone_who_may_reserve():
    def it_gives_an_approved_member_the_form_and_books(client: Client):
        member = _login(client, "approved")
        member.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
        room = _room()
        content = _detail(client, room)
        assert 'id="equip-reserve-form"' in content
        assert "data-equip-not-allowed" not in content
        _reserve(client, room)
        assert EquipmentReservation.objects.get().member == member

    def it_reads_all_set_on_the_card(client: Client):
        member = _login(client, "approved")
        member.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
        _room()
        [card] = client.get(reverse("hub_equipment_index")).context["cards"]
        assert card["access_state"] == Equipment.AccessState.OK


def describe_the_who_can_reserve_tab():
    def it_shows_the_three_choices_with_the_saved_one_picked(client: Client):
        room = _room()
        _staff_of(room.guild, _login(client, "keeper"))
        response = _tab(client, room)
        content = response.content.decode()
        assert "section: 'access'" in content
        assert [str(label) for _, label in response.context["access_form"].fields["who_can_reserve"].choices] == [
            "The Quillwork Guild's lead and staff only",
            "All guild leads and staff, and approved members",
            "Every member",
        ]
        assert response.context["access_form"]["who_can_reserve"].value() == "approved"

    def it_names_the_managers_on_a_standalone_item(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        assert "Its managers only" in _tab(client, _room(guild=None)).content.decode()

    def it_saves_the_choice_and_lands_back_on_the_tab(client: Client):
        room = _room(Access.EVERYONE)
        _staff_of(room.guild, _login(client, "keeper"))
        response = client.post(
            reverse("hub_equipment_access_save", args=[room.slug]), {"who_can_reserve": "owning_guild"}
        )
        assert response["Location"] == f"{reverse('hub_equipment_manage', args=[room.slug])}?tab=access"
        room.refresh_from_db()
        assert room.who_can_reserve == Access.OWNING_GUILD

    def it_refuses_a_choice_that_does_not_exist(client: Client):
        room = _room()
        _staff_of(room.guild, _login(client, "keeper"))
        response = client.post(reverse("hub_equipment_access_save", args=[room.slug]), {"who_can_reserve": "nobody"})
        assert response.status_code == 200
        assert response.context["active_tab"] == "access"
        assert response.context["access_form"].errors
        room.refresh_from_db()
        assert room.who_can_reserve == Access.APPROVED

    def it_403s_someone_who_does_not_manage_the_item(client: Client):
        room = _room()
        member = _login(client, "meddler")
        member.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
        response = client.post(reverse("hub_equipment_access_save", args=[room.slug]), {"who_can_reserve": "everyone"})
        assert response.status_code == 403
        room.refresh_from_db()
        assert room.who_can_reserve == Access.APPROVED


def describe_approved_members():
    def _approving_room(client: Client) -> tuple[Equipment, Member]:
        """The named guild's room, with one of its staff signed in."""
        room = _room()
        _name_approver(room.guild)
        return room, _staff_of(room.guild, _login(client, "keeper"))

    def _add(client: Client, room: Equipment, name: str) -> Any:
        return client.post(reverse("hub_equipment_reserver_add", args=[room.slug]), {"member": name})

    def _remove(client: Client, room: Equipment, member: Member) -> Any:
        return client.post(reverse("hub_equipment_reserver_remove", args=[room.slug, member.pk]))

    def it_lists_who_can_reserve_and_who_added_them(client: Client):
        room, keeper = _approving_room(client)
        for name, granted_by in (("robin", keeper.user), ("alex", None)):
            _person(name).admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS, granted_by=granted_by)
        content = _tab(client, room).content.decode()
        assert "data-approved-members" in content
        assert content.count("data-approved-member=") == 2
        assert "Robin Mosswick" in content
        assert "Not recorded" in content
        assert "Approved members are the people listed below." in content

    def it_says_so_when_nobody_is_approved(client: Client):
        room, _ = _approving_room(client)
        assert "data-approved-members-empty" in _tab(client, room).content.decode()

    def it_adds_that_one_permission_and_logs_it(client: Client):
        room, keeper = _approving_room(client)
        robin = _person("robin")
        robin.admin_capabilities.create(capability=Cap.WEBMASTER)
        response = _add(client, room, "Robin Mosswick")
        assert response["Location"].endswith("?tab=access")
        assert set(robin.admin_capabilities.values_list("capability", flat=True)) == {"webmaster", "reserve_locations"}
        assert robin.admin_capabilities.get(capability=Cap.RESERVE_LOCATIONS).granted_by == keeper.user
        row = SiteActivity.objects.get(kind=SiteActivity.Kind.PERMISSION_GRANTED)
        assert row.payload["grant"] == "reserve_locations"

    def it_removes_that_one_permission(client: Client):
        room, _ = _approving_room(client)
        robin = _person("robin")
        for capability in (Cap.WEBMASTER, Cap.RESERVE_LOCATIONS):
            robin.admin_capabilities.create(capability=capability)
        _remove(client, room, robin)
        assert list(robin.admin_capabilities.values_list("capability", flat=True)) == ["webmaster"]

    def it_404s_removing_someone_who_is_not_approved(client: Client):
        room, _ = _approving_room(client)
        assert _remove(client, room, _person("robin")).status_code == 404

    def it_opens_the_window_again_on_a_name_that_matches_nobody(client: Client):
        room, _ = _approving_room(client)
        response = _add(client, room, "Nobody Here")
        assert response.status_code == 200
        assert response.context["approve_form_open"] is True
        assert "Pick a member from the list." in response.content.decode()

    def it_lets_an_admin_with_no_guild_named(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        room = _room()
        robin = _person("robin")
        _add(client, room, "Robin Mosswick")
        assert robin.has_admin_capability(Cap.RESERVE_LOCATIONS)

    @pytest.mark.parametrize("who", ["member", "equipment_administrator", "item_manager", "unnamed_guild_staff"])
    def it_hides_the_card_from_everyone_else_and_403s_their_post(client: Client, who: str):
        room = _room()
        _name_approver(GuildFactory())
        member = _login(client, "outsider")
        if who == "equipment_administrator":
            member.admin_capabilities.create(capability=Cap.EQUIPMENT)
        elif who == "item_manager":
            EquipmentStaffMembershipFactory(equipment=room, member=member)
        elif who == "unnamed_guild_staff":
            _staff_of(room.guild, member)
        robin = _person("robin")
        alex = _person("alex")
        alex.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
        content = _tab(client, room).content.decode()
        assert "data-approved-members" not in content
        assert "data-approved-member=" not in content
        assert _add(client, room, "Robin Mosswick").status_code == 403
        assert _remove(client, room, alex).status_code == 403
        assert not robin.has_admin_capability(Cap.RESERVE_LOCATIONS)
        assert alex.has_admin_capability(Cap.RESERVE_LOCATIONS)

    def it_hides_the_card_on_an_item_not_set_to_approved_members(client: Client):
        room, _ = _approving_room(client)
        Equipment.objects.update(who_can_reserve=Access.EVERYONE)
        _person("robin")
        assert "data-approved-members" not in _tab(client, room).content.decode()
        assert _add(client, room, "Robin Mosswick").status_code == 403


def describe_reserves_the_whole_location():
    def _values(area: Any, guild: Guild | None, **changes: Any) -> dict[str, Any]:
        return {
            "name": "The Landing",
            "kind": "room",
            "guild": guild.pk if guild else "",
            "area": area.pk if area else "",
            "reserves_location": "on",
            "is_active": "on",
            **ways_data(),
            **changes,
        }

    def it_is_on_the_add_and_edit_forms(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        for url in (
            reverse("hub_equipment_add"),
            reverse("hub_equipment_manage", args=[EquipmentFactory().slug]),
        ):
            content = client.get(url).content.decode()
            assert "data-whole-location" in content
            assert "Reserves the whole location" in content

    def it_adds_a_room_for_a_location_of_its_guild(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory()
        area = LocationFactory(guild=guild)
        client.post(reverse("hub_equipment_add"), _values(area, guild))
        room = Equipment.objects.get()
        assert (room.reserves_location, room.area, room.who_can_reserve) == (True, area, Access.EVERYONE)

    def it_refuses_a_second_room_for_the_location_naming_the_first(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        area = LocationFactory(name="Landing")
        EquipmentFactory(name="First Landing", kind="room", area=area, reserves_location=True)
        response = client.post(reverse("hub_equipment_add"), _values(area, None))
        assert "First Landing already reserves the whole of Landing." in response.content.decode()
        assert Equipment.objects.count() == 1

    def it_refuses_no_location_a_tool_and_another_guild(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        area = LocationFactory(guild=GuildFactory())
        for values, message in (
            (_values(None, None), "Pick the Location it reserves."),
            (_values(area, area.guild, kind="tool"), "Only a Room or a Space can reserve a whole location."),
            (_values(area, GuildFactory()), "Pick that guild for this item."),
        ):
            assert message in client.post(reverse("hub_equipment_add"), values).content.decode()
        assert not Equipment.objects.exists()

    def it_leaves_a_kind_refused_on_its_own_field_to_that_error(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        response = client.post(reverse("hub_equipment_add"), _values(None, None, kind="boat"))
        assert set(response.context["form"].errors) == {"kind"}

    def it_saves_the_room_itself_again(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        area = LocationFactory()
        room = EquipmentFactory(kind="room", area=area, reserves_location=True)
        client.post(reverse("hub_equipment_details_save", args=[room.slug]), _values(area, None, name="Renamed"))
        room.refresh_from_db()
        assert (room.name, room.reserves_location) == ("Renamed", True)

    def it_never_says_any_active_member_can_reserve_a_limited_item(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        phrase = "Any active member can reserve the"
        assert phrase not in _tab(client, _room()).content.decode()
        assert phrase in _tab(client, EquipmentFactory()).content.decode()


def describe_site_settings():
    def _form(**data: Any) -> Any:
        from hub.forms import SiteSettingsForm

        return SiteSettingsForm(data or None, instance=SiteConfiguration.load())

    def it_offers_active_guilds_and_the_one_already_picked():
        open_guild, hidden, picked = GuildFactory(), GuildFactory(is_active=False), GuildFactory(is_active=False)
        _name_approver(picked)
        offered = set(_form().fields["reservation_approver_guild"].queryset)
        assert {open_guild, picked} <= offered
        assert hidden not in offered

    def it_shows_on_the_general_tab(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        content = client.get(reverse("hub_admin_site_settings")).content.decode()
        assert "Guild that approves members for reservations" in content

    def it_saves_the_guild(client: Client):
        _login(client, "boss", fog_role=Member.FogRole.ADMIN)
        guild = GuildFactory()
        response = client.post(
            reverse("hub_admin_site_settings"),
            {
                "org_name": "Past Lives Makerspace",
                "registration_mode": "invite_only",
                "member_event_policy": SiteConfiguration.MemberEventPolicy.APPROVAL,
                "reservation_approver_guild": guild.pk,
                "submitted_tab": "general",
                "feeds-TOTAL_FORMS": "0",
                "feeds-INITIAL_FORMS": "0",
                "feeds-MIN_NUM_FORMS": "0",
                "feeds-MAX_NUM_FORMS": "1000",
            },
        )
        assert response.status_code == 302
        assert SiteConfiguration.objects.get(pk=1).reservation_approver_guild == guild

    def it_is_found_by_search():
        from core.settings_search import indexed_settings

        setting = next(s for s in indexed_settings() if s.key == "siteconfiguration.reservation-approver-guild")
        assert setting.widget == "id_reservation_approver_guild"
        assert "approved members" in setting.keywords
