"""BDD specs for who can reserve an item, and rooms tied to their Location (#1952, part 1).

Every Who Can Reserve choice against every kind of person, on the one model guard (``booking_blockers``) and
on each road that books: free, paid checkout and the season. The request side honors ``view_as``. Then the
approved members gate, and the whole Location rule with its database constraint.
"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.core import mail
from django.db import IntegrityError, transaction
from django.test import RequestFactory
from django.utils import timezone

from core.models import SiteConfiguration
from hub.view_as import ROLE_ADMIN, ROLE_GUEST, ROLE_MEMBER, ViewAs, compute_actual_roles
from membership import equipment as equipment_service
from membership.models import AdminCapability, Equipment, EquipmentError, EquipmentReservation, Guild, Member
from membership.permissions import can_approve_reservers, can_reserve_equipment, reservable_equipment_ids
from tests.billing.factories import LateCancellationFeeFactory
from tests.membership.factories import (
    EquipmentFactory,
    EquipmentHoursFactory,
    EquipmentStaffMembershipFactory,
    GuildFactory,
    GuildStaffMembershipFactory,
    LocationFactory,
    MembershipPlanFactory,
    OrientationBookingFactory,
    OrientationTypeFactory,
)

pytestmark = pytest.mark.django_db

Cap = AdminCapability.Capability
Access = Equipment.ReserveAccess

PEOPLE = (
    "member",
    "approved",
    "other_staff",
    "other_lead",
    "own_staff",
    "own_lead",
    "item_manager",
    "equip_admin",
    "admin",
)
#: Who each choice lets book. Whoever manages the item always may.
MANAGERS = {"own_staff", "own_lead", "item_manager", "equip_admin", "admin"}
ALLOWED = {
    Access.OWNING_GUILD: MANAGERS,
    Access.APPROVED: MANAGERS | {"approved", "other_staff", "other_lead"},
    Access.EVERYONE: set(PEOPLE),
}
MATRIX = [(access, person, person in ALLOWED[access]) for access in Access for person in PEOPLE]


def _member(username: str = "thimble", **fields: object) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username=username, email=f"{username}@example.com", password="x")
    member = user.member
    member.status = Member.Status.ACTIVE
    member.full_legal_name = f"{username.title()} Mosswick"
    for name, value in fields.items():
        setattr(member, name, value)
    member.save()
    member.sync_user_permissions()
    return member


def _person(kind: str, item: Equipment) -> Member:
    """One of :data:`PEOPLE`, as they stand to ``item``."""
    member = _member(kind, fog_role=Member.FogRole.ADMIN if kind == "admin" else Member.FogRole.MEMBER)
    if kind == "approved":
        member.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
    elif kind == "other_staff":
        GuildStaffMembershipFactory(guild=GuildFactory(), member=member)
    elif kind == "other_lead":
        GuildFactory(guild_lead=member)
    elif kind == "own_staff":
        GuildStaffMembershipFactory(guild=item.guild, member=member)
    elif kind == "own_lead":
        Guild.objects.filter(pk=item.guild_id).update(guild_lead=member)
    elif kind == "item_manager":
        EquipmentStaffMembershipFactory(equipment=item, member=member)
    elif kind == "equip_admin":
        member.admin_capabilities.create(capability=Cap.EQUIPMENT)
    return member


def _slot() -> datetime:
    """10:00 two days out, inside :func:`_room`'s hours."""
    return timezone.make_aware(datetime.combine(timezone.localdate() + timedelta(days=2), time(10)))


def _room(access: str = Access.APPROVED, **fields: object) -> Equipment:
    """A room of the Quillwork Guild, open 9 to 5 two days out."""
    fields.setdefault("guild", GuildFactory(name="Quillwork Guild"))
    room = EquipmentFactory(name="Quillwork Hall", kind=Equipment.Kind.ROOM, who_can_reserve=access, **fields)
    EquipmentHoursFactory(equipment=room, weekday=_slot().weekday(), start_time=time(9), end_time=time(17))
    return Equipment.objects.select_related("guild").get(pk=room.pk)


def _request(member: Member, *, picked: str | None = None, roles: frozenset[str] | None = None):
    request = RequestFactory().get("/")
    request.user = User.objects.get(pk=member.user_id)
    request.view_as = ViewAs(actual=roles or compute_actual_roles(request.user), picked=picked)
    return request


def describe_every_choice_against_every_person():
    @pytest.mark.parametrize(("access", "person", "allowed"), MATRIX)
    def it_lets_only_the_right_people_book(access: str, person: str, allowed: bool):
        room = _room(access)
        member = _person(person, room)
        room = Equipment.objects.select_related("guild").get(pk=room.pk)
        assert (room.booking_blockers(member) == []) is allowed
        assert (room.access_state(member) == Equipment.AccessState.OK) is allowed
        assert can_reserve_equipment(_request(member), room) is allowed
        if allowed:
            assert equipment_service.reserve(room, member, _slot(), 60).pk
            return
        assert room.access_state(member) == Equipment.AccessState.NOT_ALLOWED
        with pytest.raises(EquipmentError) as refused:
            equipment_service.reserve(room, member, _slot(), 60)
        assert str(refused.value) == room.who_can_reserve_line
        assert not EquipmentReservation.objects.exists()

    @pytest.mark.parametrize("access", list(Access))
    def it_lets_the_owning_guilds_staff_hold_time_whatever_the_choice(access: str):
        room = _room(access)
        staff = _person("own_staff", room)
        hold = equipment_service.block_time(room, staff, _slot(), _slot() + timedelta(hours=1), reason="Inventory")
        assert hold.is_block


def describe_the_other_booking_roads():
    def it_refuses_a_paid_checkout_before_stripe_and_holds_nothing():
        room = _room(Access.OWNING_GUILD, pricing=Equipment.Pricing.HOURLY, hourly_rate_cents=2500)
        with patch("billing.stripe_utils.create_checkout_session") as checkout:
            with pytest.raises(EquipmentError, match="Only the Quillwork Guild's lead and staff can reserve this."):
                equipment_service.start_reservation_checkout(room, _member(), _slot(), 60)
        checkout.assert_not_called()
        assert not EquipmentReservation.objects.exists()

    def it_refuses_a_whole_season():
        today = timezone.localdate()
        bed = EquipmentFactory(
            kind=Equipment.Kind.SPACE,
            who_can_reserve=Access.APPROVED,
            season_starts_on=today + timedelta(days=5),
            season_ends_on=today + timedelta(days=50),
        )
        with pytest.raises(EquipmentError, match="approved members, can reserve this"):
            equipment_service.reserve(bed, _member(), bed.season_span()[0], bed.season_minutes)

    def it_keeps_a_reservation_made_before_the_choice_changed():
        room = _room(Access.EVERYONE)
        member = _member()
        made = equipment_service.reserve(room, member, _slot(), 60)
        Equipment.objects.update(who_can_reserve=Access.OWNING_GUILD)
        made.refresh_from_db()
        assert made.status == EquipmentReservation.Status.CONFIRMED


def describe_today_s_items():
    def it_starts_every_item_open_to_every_member():
        item = EquipmentFactory()
        assert item.who_can_reserve == Access.EVERYONE
        assert item.reserves_location is False

    def it_defaults_a_row_the_old_release_inserts():
        fields = {field.name: field for field in Equipment._meta.concrete_fields}
        assert fields["who_can_reserve"].db_default == "everyone"
        assert fields["reserves_location"].db_default is False

    def it_asks_nothing_about_items_open_to_everyone(django_assert_num_queries):
        items = [EquipmentFactory(), EquipmentFactory()]
        member = _member()
        with django_assert_num_queries(0):
            assert member.reservable_equipment_ids(items) == {item.pk for item in items}

    def it_costs_the_same_for_one_limited_item_as_for_many(django_assert_max_num_queries):
        guild = GuildFactory()
        items = [EquipmentFactory(guild=guild, who_can_reserve=Access.APPROVED) for _ in range(4)]
        member = _member()
        with django_assert_max_num_queries(5) as one:
            assert member.reservable_equipment_ids(items[:1]) == set()
        with django_assert_max_num_queries(len(one.captured_queries)):
            assert member.reservable_equipment_ids(items) == set()


def describe_what_someone_left_out_reads():
    def it_names_the_owning_guild():
        assert _room(Access.OWNING_GUILD).who_can_reserve_line == (
            "Only the Quillwork Guild's lead and staff can reserve this."
        )
        assert _room(Access.OWNING_GUILD, guild=None).who_can_reserve_line == "Only its managers can reserve this."

    def it_names_guild_staff_and_approved_members():
        assert _room().who_can_reserve_line == ("Only guild leads and staff, and approved members, can reserve this.")

    def it_reads_that_alone_before_an_orientation_or_an_unpaid_fee():
        room = EquipmentFactory(who_can_reserve=Access.APPROVED, unlocking_orientations=[OrientationTypeFactory()])
        member = _member()
        LateCancellationFeeFactory(orientation_booking=OrientationBookingFactory(member=member, status="cancelled"))
        assert room.booking_blockers(member) == [room.who_can_reserve_line]
        assert room.access_state(member) == Equipment.AccessState.NOT_ALLOWED

    def it_still_asks_an_allowed_person_for_their_orientation():
        room = EquipmentFactory(who_can_reserve=Access.APPROVED, unlocking_orientations=[OrientationTypeFactory()])
        assert room.access_state(_person("approved", room)) == Equipment.AccessState.NEEDS_ORIENTATION

    def it_tells_a_former_member_about_their_membership_first():
        former = _member(status=Member.Status.FORMER)
        former.admin_capabilities.create(capability=Cap.RESERVE_LOCATIONS)
        room = _room()
        assert room.booking_blockers(former) == ["Your membership needs to be active to reserve equipment."]


def describe_view_as():
    def it_gives_an_admin_previewing_as_a_member_a_members_answer():
        admin = _member(fog_role=Member.FogRole.ADMIN)
        room = _room(Access.OWNING_GUILD)
        assert can_reserve_equipment(_request(admin), room) is True
        assert can_reserve_equipment(_request(admin, picked=ROLE_MEMBER), room) is False

    def it_drops_guild_staff_previewing_as_a_guest_and_keeps_a_granted_duty():
        room = _room()
        staff = _person("other_staff", room)
        approved = _person("approved", room)
        roles = frozenset({ROLE_ADMIN, ROLE_MEMBER, ROLE_GUEST})
        assert reservable_equipment_ids(_request(staff, picked=ROLE_GUEST, roles=roles), [room]) == set()
        assert reservable_equipment_ids(_request(approved, picked=ROLE_GUEST, roles=roles), [room]) == {room.pk}


def describe_can_approve_reservers():
    def _named(room: Equipment) -> None:
        config = SiteConfiguration.load()
        config.reservation_approver_guild = room.guild
        config.save()

    @pytest.mark.parametrize(
        ("person", "allowed"),
        [(person, person in {"own_staff", "own_lead", "admin"}) for person in PEOPLE],
    )
    def it_is_admins_and_the_named_guilds_lead_and_staff(person: str, allowed: bool):
        room = _room()
        _named(room)
        member = _person(person, room)
        room = Equipment.objects.select_related("guild").get(pk=room.pk)
        assert can_approve_reservers(_request(member), room) is allowed

    def it_is_admins_alone_while_no_guild_is_named():
        room = _room()
        assert can_approve_reservers(_request(_person("own_staff", room)), room) is False
        assert can_approve_reservers(_request(_person("admin", room)), room) is True

    def it_refuses_the_named_guild_on_another_guilds_item_they_manage():
        room = _room()
        _named(room)
        staff = _person("own_staff", room)
        for other in (EquipmentFactory(guild=GuildFactory()), EquipmentFactory(guild=None)):
            Equipment.objects.filter(pk=other.pk).update(who_can_reserve=Access.APPROVED)
            EquipmentStaffMembershipFactory(equipment=other, member=staff)
            other.refresh_from_db()
            assert can_approve_reservers(_request(staff), other) is False

    @pytest.mark.parametrize("access", [Access.OWNING_GUILD, Access.EVERYONE])
    def it_needs_the_middle_choice(access: str):
        room = _room(access)
        assert can_approve_reservers(_request(_person("admin", room)), room) is False

    def it_refuses_an_admin_previewing_as_a_member():
        room = _room()
        assert can_approve_reservers(_request(_person("admin", room), picked=ROLE_MEMBER), room) is False


def describe_the_permission():
    def it_emails_the_member_what_it_does_and_links_reservations(django_capture_on_commit_callbacks):
        granter = _member("granter", fog_role=Member.FogRole.ADMIN)
        with django_capture_on_commit_callbacks(execute=True):
            _member().set_admin_capability(Cap.RESERVE_LOCATIONS, True, granted_by=granter.user)
        [email] = [e for e in mail.outbox if e.subject.startswith("You have been granted")]
        assert email.subject == "You have been granted Permission to Reserve Locations"
        assert AdminCapability.DESCRIPTIONS[Cap.RESERVE_LOCATIONS] in " ".join(str(email.body).split())
        assert "/reservations/" in email.body

    def it_survives_its_guild_being_deleted():
        guild = GuildFactory()
        config = SiteConfiguration.load()
        config.reservation_approver_guild = guild
        config.save()
        guild.delete()
        assert SiteConfiguration.objects.get(pk=1).reservation_approver_guild is None


def describe_whole_location_problem():
    def _problem(**changes: object) -> str:
        values = {"kind": Equipment.Kind.ROOM, "exclude_pk": None, **changes}
        if "area" not in values:
            guild = GuildFactory(name="Quillwork Guild")
            values = {"area": LocationFactory(name="Quillwork Hall", guild=guild), "guild": guild, **values}
        return Equipment.whole_location_problem(**values)

    @pytest.mark.parametrize("kind", [Equipment.Kind.ROOM, Equipment.Kind.SPACE])
    def it_accepts_a_room_or_space_under_the_locations_guild(kind: str):
        assert _problem(kind=kind) == ""

    def it_accepts_a_standalone_room_in_a_location_with_no_guild():
        assert _problem(area=LocationFactory(), guild=None) == ""

    def it_needs_a_location():
        assert _problem(area=None, guild=None) == "Pick the Location it reserves."

    def it_refuses_a_tool():
        assert _problem(kind=Equipment.Kind.TOOL).startswith("Only a Room or a Space can reserve a whole location.")

    def it_needs_the_locations_own_guild():
        assert _problem(guild=GuildFactory()) == (
            "Quillwork Hall belongs to the Quillwork Guild. Pick that guild for this item."
        )
        assert _problem(area=LocationFactory(name="Landing"), guild=GuildFactory()) == (
            "Landing belongs to no guild, so make this item Standalone."
        )

    def it_names_the_first_item_of_a_location_and_ignores_the_item_itself():
        area = LocationFactory(name="Landing")
        first = EquipmentFactory(name="The Landing", kind=Equipment.Kind.ROOM, area=area, reserves_location=True)
        assert _problem(area=area, guild=None) == "The Landing already reserves the whole of Landing."
        assert _problem(area=area, guild=None, exclude_pk=first.pk) == ""

    def it_ignores_an_item_that_only_sits_in_the_location():
        area = LocationFactory()
        EquipmentFactory(kind=Equipment.Kind.SPACE, area=area)
        assert _problem(area=area, guild=None) == ""

    def it_is_held_by_the_database_too():
        area = LocationFactory()
        EquipmentFactory(area=area, reserves_location=True)
        EquipmentFactory(area=area)
        with pytest.raises(IntegrityError), transaction.atomic():
            EquipmentFactory(area=area, reserves_location=True)
