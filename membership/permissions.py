"""Edit-permission helpers — the single source of truth for "who may edit what".

Guild-lead authority comes **solely** from the ``Guild.guild_lead`` foreign key.
No FOG role, Django group, or ``is_staff`` flag is required: the moment a Member
is set as a guild's lead, they can edit that guild and its classes. The admin
``fog_role`` is the only cross-guild tier: own guild = leadership, every guild = admin.
A "guild officer" is a member who leads or staffs a guild, never a role (ADR 0004).

These request-level helpers honor ``view_as`` preview mode — an admin previewing
as a lower role sees exactly what that viewer would. For role-independent checks
(management commands, model logic, tests) use ``Member.can_edit_guild`` /
``Member.can_edit_class`` instead, which read the member's actual roles.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Exists, Q, TextChoices

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django.db.models import QuerySet
    from django.http import HttpRequest

    from classes.models import Category, ClassOffering
    from membership.models import (
        CalendarEvent,
        CommunityEvent,
        Equipment,
        EquipmentReservation,
        Guild,
        Member,
        OrientationBooking,
        OrientationRecord,
        OrientationType,
        WikiPage,
        WikiPageQuerySet,
    )


def is_effective_staff(request: HttpRequest) -> bool:
    """True when the request's *effective* role is admin: the one tier that edits every guild and class.

    "Effective" means it respects ``view_as`` preview — an admin previewing as a
    member is not effective staff. The name predates ADR 0004, which retired the
    cross-guild Guild Officer role; it now means exactly :func:`_is_effective_admin`.
    """
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.is_admin


def _is_effective_admin(request: HttpRequest) -> bool:
    """True when the request's effective role is admin (``view_as`` aware)."""
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.is_admin


def is_actual_admin(request: HttpRequest) -> bool:
    """True when the user's own role is admin, whatever ``view_as`` previews: ``fog_admin_required``'s test.

    A preview neither grants nor removes it, so an admin previewing as a member keeps the power
    and nobody previewing gains it.
    """
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.actual_is_admin


def can_change_message(request: HttpRequest, author_user_id: int | None) -> bool:
    """True when this request may edit or delete a thread message (#1140): its author, or an admin.

    Covers every thread (``core.threads``) and kiln ticket messages. The admin test is the actual
    role (:func:`is_actual_admin`), so an admin may change any message, a carried over note with no
    author included. The caller has already checked the viewer may see the thread.
    """
    if not request.user.is_authenticated:
        return False
    if is_actual_admin(request):
        return True
    return author_user_id is not None and author_user_id == request.user.pk


def _editing_member(request: HttpRequest) -> Member | None:
    """The linked Member behind this request when it may act as a member, else None.

    Returns None unless the user is authenticated, the effective ``view_as`` role
    is at least Member, and a Member is linked. This mirrors the gate the hub edit
    helpers have always used, so an admin previewing as Guest gets no edit rights.
    """
    if not request.user.is_authenticated:
        return None
    view_as = getattr(request, "view_as", None)
    if view_as is None or not view_as.is_member:
        return None
    return getattr(request.user, "member", None)


def can_edit_guild(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may edit the guild: admin, the lead, or any staff member."""
    if is_effective_staff(request):
        return True
    member = _editing_member(request)
    return member is not None and (guild.guild_lead_id == member.pk or guild.is_staffed_by(member))


def can_manage_cubbies(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may run the guild's cubbies (#1015): an admin, the lead, or any staff member.

    The :func:`can_edit_guild` rule: a guild's shelves, prices, rentals and waitlist are the
    guild's own business. ``view_as`` aware, so an admin previewing as a lower role is refused
    like that role.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return True
    member = _editing_member(request)
    return member is not None and (guild.guild_lead_id == member.pk or guild.is_staffed_by(member))


def fining_officers(*guilds: Guild) -> QuerySet[Member]:
    """The guilds' officers under the fines policy (#1676): each lead, Co-Lead, Secretary and Treasurer.

    Narrower than :func:`can_manage_cubbies`: an Orientor, or staff with a custom title, is not one.
    """
    from membership.models import GuildStaffMembership, Member

    rows = GuildStaffMembership.objects.filter(guild__in=guilds, role__in=_fining_roles())
    leads = [guild.guild_lead_id for guild in guilds if guild.guild_lead_id is not None]
    return Member.objects.filter(Q(pk__in=leads) | Q(pk__in=rows.values("member")))


def _fining_roles() -> tuple[str, ...]:
    from membership.models import GuildStaffMembership

    role = GuildStaffMembership.Role
    return (role.CO_LEAD, role.SECRETARY, role.TREASURER)


def fining_guilds(request: HttpRequest) -> QuerySet[Guild]:
    """The guilds this request may fine a member for (#1676), name-ordered.

    An admin gets every active guild; anyone else the guilds they lead or hold an officer role on
    (:func:`fining_officers`). ``view_as`` aware, like every helper here.
    """
    from membership.models import Guild, GuildStaffMembership

    if is_effective_staff(request):
        return Guild.objects.filter(is_active=True).order_by("name")
    member = _editing_member(request)
    if member is None:
        return Guild.objects.none()
    rows = GuildStaffMembership.objects.filter(member=member, role__in=_fining_roles())
    return Guild.objects.filter(Q(guild_lead=member) | Q(pk__in=rows.values("guild"))).order_by("name")


def can_fine(request: HttpRequest, guild: Guild | None) -> bool:
    """True when this request may fine a member for ``guild`` (#1676): one of its officers, or an admin.

    With no guild space involved (``None``) no guild's officers have standing, so only an admin may.
    """
    if is_effective_staff(request):
        return True
    member = _editing_member(request)
    return guild is not None and member is not None and fining_officers(guild).filter(pk=member.pk).exists()


def can_invite_to_guild(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may invite members to join ``guild`` (#1137).

    The :func:`can_manage_cubbies` rule (an admin, the lead, or any staff member; ``view_as``
    aware), on a guild members can see: a hidden guild
    (``is_active`` off) opens for nobody but its own leaders, so an invitee could not reach it.
    """
    return guild.is_active and can_manage_cubbies(request, guild)


def can_set_class_reviewers(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may flip a staff member's Class Reviewer switch on ``guild`` (#816).

    Narrower than :func:`can_edit_guild`: only an admin (``view_as`` aware) or the guild's own
    lead. Staff see the switch but cannot change it, because choosing who
    reviews classes for the guild is the lead's call.
    """
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return True
    member = _editing_member(request)
    return member is not None and guild.guild_lead_id == member.pk


def can_view_guild(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may open the guild's page.

    A hidden guild (``is_active=False``) is private to admins (``view_as`` aware) and the
    guild's own lead and staff. The Help Center's example guild stays open to every signed
    in member: it is hidden by design and the guides link straight to it.
    """
    from membership.models import EXAMPLE_GUILD_SLUG

    if guild.is_active or guild.slug == EXAMPLE_GUILD_SLUG:
        return True
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return True
    member = _editing_member(request)
    return member is not None and member.staffed_guilds.filter(pk=guild.pk).exists()


def sidebar_guilds(request: HttpRequest) -> QuerySet[Guild]:
    """The sidebar's guilds, name-ordered, in one query with nothing read beforehand: the
    member-facing list (``Guild.objects.visible()``'s rule: active guilds, and the example guild
    while ``display_demo_guild`` is on, read here as a subquery) plus the hidden guilds this
    request may open (:func:`can_view_guild`), so a hidden guild's admins and staff can find it.
    The example guild never joins through the hidden leg.
    """
    from core.models import SiteConfiguration
    from membership.models import EXAMPLE_GUILD_SLUG, Guild

    demo_on = Exists(SiteConfiguration.objects.filter(pk=1, display_demo_guild=True))
    listed = Q(is_active=True) | (Q(slug=EXAMPLE_GUILD_SLUG) & Q(demo_on))
    hidden = Q(is_active=False) & ~Q(slug=EXAMPLE_GUILD_SLUG)
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return Guild.objects.filter(listed | hidden).order_by("name")
    member = _editing_member(request)
    if member is None:
        return Guild.objects.filter(listed).order_by("name")
    staffed = Q(pk__in=member.staffed_guilds.values("pk"))
    return Guild.objects.filter(listed | (hidden & staffed)).order_by("name")


def manageable_guilds(request: HttpRequest) -> QuerySet[Guild]:
    """The guilds this request may edit, name-ordered, as a queryset (one query when read).

    The queryset form of :func:`can_edit_guild`: an effective admin gets every
    active guild, so their lists skip the hidden ones; anyone else gets every guild they lead or
    staff, hidden ones included, because the guild settings page and its orientations still
    work for a hidden guild. Same legs, same ``view_as`` preview, so every guild listed passes
    :func:`can_edit_guild`. An equipment manager who is not on a guild's staff gets nothing.
    """
    from membership.models import Guild

    if is_effective_staff(request):
        return Guild.objects.filter(is_active=True).order_by("name")
    member = _editing_member(request)
    if member is None:
        return Guild.objects.none()
    return member.staffed_guilds.order_by("name")


def runs_member_actions(request: HttpRequest) -> bool:
    """True when this request gets the member Actions menu (#1889): an admin, or anyone who leads or staffs a guild.

    ``view_as`` aware, so an admin previewing as a member with no guild sees no menu. One query, none for an admin.
    """
    return is_effective_staff(request) or manageable_guilds(request).exists()


def actionable_members(request: HttpRequest) -> QuerySet[Member]:
    """The members this request may act on from the member Actions menu (#1889): the ones it can already find.

    An admin (``view_as`` aware) gets everyone. A guild's lead or staff get the members listed on
    the Member Directory plus every follower of a guild they run, so a member hidden from the
    directory stays out of reach of a lead whose guild they never joined. Anyone else gets nobody.
    """
    from membership.models import GuildMembership, Member

    if is_effective_staff(request):
        return Member.objects.all()
    guild_ids = [guild.pk for guild in manageable_guilds(request)]
    if not guild_ids:
        return Member.objects.none()
    return Member.objects.filter(
        Q(pk__in=Member.objects.directory_visible().values("pk"))
        | Q(pk__in=GuildMembership.objects.filter(guild__in=guild_ids).values("member"))
    )


def cubby_guilds(request: HttpRequest) -> QuerySet[Guild]:
    """The guilds whose cubbies this request may run, name-ordered, as a queryset (one query when read).

    The queryset form of :func:`can_manage_cubbies` (#1015): an admin (``view_as`` aware) gets
    every active guild; anyone else gets every guild they lead or staff, hidden ones included,
    because the manager still works for a hidden guild. Same legs, same ``view_as`` preview, so
    every guild listed passes :func:`can_manage_cubbies`; an admin also passes it for a hidden
    guild, which this list leaves out, as :func:`manageable_guilds` does.
    """
    from membership.models import Guild

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return Guild.objects.filter(is_active=True).order_by("name")
    member = _editing_member(request)
    if member is None:
        return Guild.objects.none()
    return member.staffed_guilds.order_by("name")


def guilds_for_new_orientation(request: HttpRequest) -> list[Guild]:
    """The guilds this request may add an orientation to, name-ordered, in one query.

    The list behind the Orientations page's "+ Add an Orientation" button (#637):
    :func:`manageable_guilds`, read.
    """
    return list(manageable_guilds(request))


def member_runs_anything(member: Member) -> bool:
    """Whether ``member`` leads or staffs a guild, or holds an equipment staff row, in ONE query (#768).

    The role question behind the Manage Bookings sidebar entry and its Your Hours card, asked
    of the member's actual rows (no ``view_as``): one EXISTS over the three leadership joins,
    where :attr:`Member.is_guild_lead`, :attr:`Member.is_guild_staff` and an equipment staff
    read would cost three. The admin tier is not leadership; the request form,
    :func:`runs_bookings`, adds it.
    """
    from membership.models import Member

    return (
        Member.objects.filter(pk=member.pk)
        .filter(
            Q(led_guilds__isnull=False)
            | Q(guild_staff_roles__isnull=False)
            | Q(equipment_staff_memberships__isnull=False)
        )
        .exists()
    )


def runs_bookings(request: HttpRequest) -> bool:
    """True when this request runs orientations or equipment: the Manage Bookings gate (#768).

    An admin (``view_as`` aware, no query), else a member who leads or staffs a
    guild or holds an equipment staff row (:func:`member_runs_anything`, one query). Read on
    every hub page for the sidebar, so it deliberately asks about roles, never rows, and
    skips the EQUIPMENT capability leg :func:`manages_orientations` carries: that is a
    second query for everyone who has nothing to run, which is most of the roster.
    """
    if is_effective_staff(request):
        return True
    member = _editing_member(request)
    return member is not None and member_runs_anything(member)


def can_manage_orientations(request: HttpRequest, guild: Guild) -> bool:
    """True when this request may run the guild's orientations.

    Anyone who can edit the guild can run its orientations — that now includes every
    staff member (orientors are a staff role). Honors ``view_as`` preview mode like the
    other helpers, so an admin previewing as a member sees only what that viewer would.
    """
    return can_edit_guild(request, guild)


def can_edit_orienter_hours(request: HttpRequest, guild: Guild, orienter: Member | None) -> bool:
    """True when this request may edit ``orienter``'s recurring orientation hours in ``guild``.

    Own hours: anyone who may manage the guild's orientations (lead, staff, admin) — but
    ONLY while actually on this guild's leadership. An admin who
    is not on the guild's staff must not publish hours for themselves: ``generate_slots``
    skips non-leadership personal rules, so such a save would be a silent no-op — fail
    loudly here instead (they can still edit-on-behalf, the ``orienter != self`` path).
    Someone else's hours, or the guild-level rows (``orienter is None``): an admin
    or the ``guild_lead`` holder only. This is deliberately the first intra-staff
    authority distinction (a locked spec decision) — widening it later happens here.
    """
    member = _editing_member(request)
    if orienter is not None and member is not None and orienter.pk == member.pk:
        if all(leader.pk != member.pk for leader in guild.leadership_members()):
            return False  # self scope off this guild's leadership would only make dead rules
        return can_manage_orientations(request, guild)
    if is_effective_staff(request):
        return True
    return member is not None and guild.guild_lead_id == member.pk


def can_edit_equipment_orienter_hours(request: HttpRequest, equipment: Equipment, orienter: Member | None) -> bool:
    """True when this request may edit ``orienter``'s recurring orientation hours on ``equipment``.

    The equipment twin of :func:`can_edit_orienter_hours`. Own hours: anyone who may
    manage the equipment (all three tiers) — but ONLY while actually one of the tool's
    orientors. An admin or capability holder who has not been added on the Staff tab must
    not publish hours for themselves: ``_rule_generates`` skips personal rules whose owner
    is off ``orienter_members()``, so such a save would be a silent no-op — fail loudly
    here instead (they can still edit on behalf, the ``orienter != self`` path).
    Someone else's hours, or the shared rows (``orienter is None``): a full admin
    (``view_as``-aware), an EQUIPMENT capability holder (preview-independent, like every
    capability gate), or the owning guild's lead. A plain per-equipment manager therefore
    edits only their own hours.
    """
    from membership.models import AdminCapability

    member = _editing_member(request)
    if orienter is not None and member is not None and orienter.pk == member.pk:
        if all(runner.pk != member.pk for runner in equipment.orienter_members()):
            return False  # self scope off this tool's orientors would only make dead rules
        return can_manage_equipment(request, equipment)
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return True
    actual_member: Member | None = getattr(request.user, "member", None)
    if actual_member is not None and actual_member.has_admin_capability(AdminCapability.Capability.EQUIPMENT):
        return True
    guild = equipment.guild
    return member is not None and guild is not None and guild.guild_lead_id == member.pk


def can_manage_equipment(request: HttpRequest, equipment: Equipment) -> bool:
    """True when this request may manage the equipment (its manage panel, details, staff).

    The rules live in :func:`manageable_equipment_ids`; this asks it about one item.
    """
    return equipment.pk in manageable_equipment_ids(request, [equipment])


def manageable_equipment_ids(request: HttpRequest, items: Iterable[Equipment]) -> set[int]:
    """The pks of ``items`` this request may manage, in a fixed number of queries however many.

    The request side of :meth:`Member.manageable_equipment_ids`, which holds the three tiers:
    the site tier is read here, the guild and resource tiers are the editing member's
    :meth:`Member.led_or_staffed_equipment_ids`. Guild leadership gets no blanket grant.

    The admin leg honors ``view_as`` preview, but the capability leg is deliberately
    **preview-independent** — it reads the request's actual linked member, like every
    house capability gate (``hub.view_as._capability_or_admin_required``): a granted
    duty follows the person, not the preview. Migration 0161 backfills EQUIPMENT onto
    every existing admin, so in practice a previewing admin keeps manage access.

    At most three queries: the capability, then the two below the site tier. Each item's
    ``guild`` should be loaded (``select_related`` or the guild's own related manager).
    """
    from membership.models import AdminCapability

    items = list(items)
    if not items:
        return set()
    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return {item.pk for item in items}
    actual_member: Member | None = getattr(request.user, "member", None)
    if actual_member is not None and actual_member.has_admin_capability(AdminCapability.Capability.EQUIPMENT):
        return {item.pk for item in items}
    member = _editing_member(request)
    if member is None:
        return set()
    return member.led_or_staffed_equipment_ids(items)


def reservable_equipment_ids(request: HttpRequest, items: Iterable[Equipment]) -> set[int]:
    """The pks of ``items`` whose Who Can Reserve setting lets this request book them (#1952).

    The request side of :meth:`Member.reservable_equipment_ids`, one rule (:meth:`Equipment.reservable_ids`):
    the manage legs are :func:`manageable_equipment_ids`, the guild leg is the editing member's, so both honor
    ``view_as``, and "Can reserve locations" is read off the actual member like every capability gate.
    """
    from membership.models import AdminCapability, Equipment

    def manageable(limited: Iterable[Equipment]) -> set[int]:
        return manageable_equipment_ids(request, limited)

    def reserves_shared() -> bool:
        member = _editing_member(request)
        if member is not None and member.staffed_guilds.exists():
            return True
        return _capability_counts(request, AdminCapability.Capability.RESERVE_LOCATIONS, honour_preview=False)

    return Equipment.reservable_ids(items, manageable, reserves_shared)


def can_reserve_equipment(request: HttpRequest, equipment: Equipment) -> bool:
    """True when Who Can Reserve lets this request book ``equipment``: :func:`reservable_equipment_ids` on one item."""
    return equipment.pk in reservable_equipment_ids(request, [equipment])


def can_approve_reservers(request: HttpRequest, equipment: Equipment) -> bool:
    """True when this request may add and remove Approved Members from ``equipment``'s Who Can Reserve tab (#1952).

    The item must be set to guild staff and approved members. Then an admin (``view_as`` aware) may, or the lead
    and staff of the guild Site Settings names, on that guild's own items. An Equipment Administrator or an item's
    own manager who is neither may not.
    """
    from core.models import SiteConfiguration
    from membership.models import Equipment

    if equipment.who_can_reserve != Equipment.ReserveAccess.APPROVED:
        return False
    if is_effective_staff(request):
        return True
    guild = equipment.guild
    if guild is None or SiteConfiguration.load().reservation_approver_guild_id != guild.pk:
        return False
    return can_edit_guild(request, guild)


def _capability_counts(request: HttpRequest, capability: str, *, honour_preview: bool) -> bool:
    """Whether the request's actual member holds ``capability``, read as a list's scope would.

    Every action gate reads a capability whatever the preview (a granted duty follows the
    person). A list that shows the effective role honestly (``honour_preview``) drops it while
    the viewer previews another role, because migration 0161 gave every admin EQUIPMENT and an
    admin previewing as a member must see what that member would.
    """
    view_as = getattr(request, "view_as", None)
    if honour_preview and view_as is not None and view_as.is_previewing:
        return False
    actual_member: Member | None = getattr(request.user, "member", None)
    return actual_member is not None and actual_member.has_admin_capability(capability)


def _orientation_owner_scope(
    request: HttpRequest, *, guild_path: str, type_path: str = "orientation_type", honour_preview: bool = False
) -> Q:
    """The rows whose orientation this request may run, as a ``Q`` over an orientation type.

    The queryset form of ``hub.views._require_can_manage_booking``: a guild owned row
    follows ``can_manage_orientations`` on its guild (an admin, else the guild's lead
    or staff), an equipment owned row follows ``can_manage_equipment`` on its equipment
    (admin, the EQUIPMENT capability, else the owning guild's lead or staff or an equipment
    staff row). ``type_path`` reaches the orientation type from the queried model
    (``orientation_type`` for a booking or a record, ``""`` for the type itself).
    ``guild_path`` names the guild the guild rule reads: the booking's own denormalized
    ``guild`` for a booking, ``orientation_type__guild`` for a record, ``guild`` for a type.
    ``honour_preview`` drops the capability leg while the viewer previews another role (the
    Bookings tab's list); the default matches the action gates exactly.
    """
    from membership.models import AdminCapability

    def _on_type(lookup: str) -> str:
        return f"{type_path}__{lookup}" if type_path else lookup

    guild_owned = Q(**{_on_type("equipment__isnull"): True})
    equipment_owned = Q(**{_on_type("equipment__isnull"): False})
    member = _editing_member(request)
    if is_effective_staff(request):
        guild_scope = guild_owned
    elif member is not None:
        guild_scope = guild_owned & (
            Q(**{f"{guild_path}__guild_lead": member}) | Q(**{f"{guild_path}__staff_memberships__member": member})
        )
    else:
        guild_scope = Q(pk__in=[])
    view_as = getattr(request, "view_as", None)
    if (view_as is not None and view_as.is_admin) or _capability_counts(
        request, AdminCapability.Capability.EQUIPMENT, honour_preview=honour_preview
    ):
        equipment_scope = equipment_owned
    elif member is not None:
        equipment_scope = equipment_owned & (
            Q(**{_on_type("equipment__guild__guild_lead"): member})
            | Q(**{_on_type("equipment__guild__staff_memberships__member"): member})
            | Q(**{_on_type("equipment__staff_memberships__member"): member})
        )
    else:
        equipment_scope = Q(pk__in=[])
    return guild_scope | equipment_scope


def manageable_orientation_bookings(
    request: HttpRequest, queryset: QuerySet[OrientationBooking], *, honour_preview: bool = False
) -> QuerySet:
    """``queryset`` narrowed to bookings this request may run: the queryset form of ``_require_can_manage_booking``.

    A booking is in it exactly when ``hub.views._require_can_manage_booking`` lets the request
    act on it (``tests/membership/manageable_orientation_bookings_spec.py`` pins the parity).
    The match is a ``pk__in`` subquery rather than ``.distinct()``, so the staff joins never
    duplicate a row and the caller's ordering and pagination stay plain. ``honour_preview``
    gives the Bookings tab's list scope instead: the same, minus a capability the viewer is
    previewing away (see :func:`_capability_counts`). Action gates never pass it.
    """
    from membership.models import OrientationBooking

    in_scope = OrientationBooking.objects.filter(
        _orientation_owner_scope(request, guild_path="guild", honour_preview=honour_preview)
    )
    return queryset.filter(pk__in=in_scope.values("pk"))


def manageable_orientation_records(request: HttpRequest, queryset: QuerySet[OrientationRecord]) -> QuerySet:
    """``queryset`` narrowed to hand recorded orientations (#465) on types this request may run.

    The same owner rule as :func:`manageable_orientation_bookings`, read through the record's type.
    Only the Bookings tab's list reads it, so it always honours a preview.
    """
    from membership.models import OrientationRecord

    in_scope = OrientationRecord.objects.filter(
        _orientation_owner_scope(request, guild_path="orientation_type__guild", honour_preview=True)
    )
    return queryset.filter(pk__in=in_scope.values("pk"))


def manageable_orientation_types(
    request: HttpRequest, queryset: QuerySet[OrientationType], *, honour_preview: bool = False
) -> QuerySet:
    """``queryset`` narrowed to orientation types this request runs: what Record Orientation offers (#630).

    The queryset form of ``hub.views._require_can_run_orientation_type``, the same owner rule
    as :func:`manageable_orientation_bookings` read on the type itself
    (``tests/membership/manageable_orientation_bookings_spec.py`` pins the parity). Retired
    types stay in it: a record is history. ``honour_preview`` is the list scope, as there.
    """
    from membership.models import OrientationType

    in_scope = OrientationType.objects.filter(
        _orientation_owner_scope(request, guild_path="guild", type_path="", honour_preview=honour_preview)
    )
    return queryset.filter(pk__in=in_scope.values("pk"))


def holds_orientor_role(request: HttpRequest) -> bool:
    """True when this request's member holds the Orientor role on any guild (#1097).

    The audience of the Orientations page payouts card: the people who give orientations and
    get paid for them. Narrower than :func:`manages_orientations` on purpose; admins,
    EQUIPMENT holders, leads and other staff roles do not count unless they also hold the role.
    ``view_as`` aware through :func:`_editing_member`, so a preview below Member sees no card.
    """
    from membership.models import GuildStaffMembership

    member = _editing_member(request)
    return (
        member is not None
        and GuildStaffMembership.objects.filter(member=member, role=GuildStaffMembership.Role.ORIENTER).exists()
    )


def manages_orientations(request: HttpRequest, *, honour_preview: bool = False) -> bool:
    """True when this request runs some orientation: the gate on the staff endpoints (export, Add Member).

    An admin (``view_as`` aware), an EQUIPMENT capability holder (preview
    independent, like :func:`manageable_equipment_ids`), or a member who leads or staffs any
    guild or staffs any equipment. It asks about roles, not rows, so a new lead with nothing
    booked yet still gets the staff view (Add Member, the hours nudge). ``honour_preview``
    is the Bookings tab's staff view question: the same, minus a capability being previewed away.
    """
    from membership.models import AdminCapability, EquipmentStaffMembership, Guild

    if is_effective_staff(request):
        return True
    if _capability_counts(request, AdminCapability.Capability.EQUIPMENT, honour_preview=honour_preview):
        return True
    member = _editing_member(request)
    if member is None:
        return False
    return (
        Guild.objects.filter(Q(guild_lead=member) | Q(staff_memberships__member=member)).exists()
        or EquipmentStaffMembership.objects.filter(member=member).exists()
    )


def _equipment_scope(request: HttpRequest, *, honour_preview: bool, prefix: str = "") -> Q | None:
    """The equipment this request may manage as a ``Q``, or None for every item.

    The queryset form of :func:`can_manage_equipment`: a full admin (``view_as`` aware) or an
    EQUIPMENT capability holder manages all of it; otherwise the owning guild's lead or staff,
    or an equipment staff row, as in :func:`manageable_equipment_ids`. ``prefix`` reaches the equipment from the queried model
    (``""`` for :class:`Equipment` itself, ``"equipment__"`` for a reservation).
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if (view_as is not None and view_as.is_admin) or _capability_counts(
        request, AdminCapability.Capability.EQUIPMENT, honour_preview=honour_preview
    ):
        return None
    member = _editing_member(request)
    if member is None:
        return Q(pk__in=[])
    return (
        Q(**{f"{prefix}guild__guild_lead": member})
        | Q(**{f"{prefix}guild__staff_memberships__member": member})
        | Q(**{f"{prefix}staff_memberships__member": member})
    )


def manageable_equipment(
    request: HttpRequest, queryset: QuerySet[Equipment], *, honour_preview: bool = False
) -> QuerySet:
    """``queryset`` narrowed to equipment this request may manage: the queryset form of :func:`can_manage_equipment` (#768).

    An item is in it exactly when :func:`can_manage_equipment` is true for it. ``honour_preview``
    is a list's scope (the Manage Bookings home's What You Run): the same, minus a capability
    the viewer is previewing away (:func:`_capability_counts`). A ``pk__in`` subquery, so the
    staff joins never repeat a row.
    """
    from membership.models import Equipment

    scope = _equipment_scope(request, honour_preview=honour_preview)
    if scope is None:
        return queryset
    in_scope = Equipment.objects.filter(scope)
    return queryset.filter(pk__in=in_scope.values("pk"))


def manages_all_equipment(request: HttpRequest, *, honour_preview: bool = False) -> bool:
    """True when this request manages every item: the site tier of :func:`can_manage_equipment` (#768).

    A full admin (``view_as`` aware) or an EQUIPMENT capability holder, which is where a list
    stops asking "which ones" and shows every active item. ``honour_preview`` drops a capability
    the viewer is previewing away, as :func:`manageable_equipment` does.
    """
    return _equipment_scope(request, honour_preview=honour_preview) is None


def _reservation_scope(request: HttpRequest, *, honour_preview: bool) -> Q | None:
    """The reservations this request may manage as a ``Q``, or None for every one.

    :func:`_equipment_scope` read through a reservation's equipment.
    """
    return _equipment_scope(request, honour_preview=honour_preview, prefix="equipment__")


def manageable_reservations(
    request: HttpRequest, queryset: QuerySet[EquipmentReservation], *, honour_preview: bool = False
) -> QuerySet:
    """``queryset`` narrowed to reservations on equipment this request may manage (#627).

    A reservation is in it exactly when :func:`can_manage_equipment` is true for its equipment
    (``tests/membership/manageable_reservations_spec.py`` pins the parity). ``honour_preview``
    is the Reservations Bookings tab's list scope: the same, minus a capability the viewer is
    previewing away (:func:`_capability_counts`). Action gates never pass it. A ``pk__in``
    subquery, so the staff joins never repeat a row.
    """
    from membership.models import EquipmentReservation

    scope = _reservation_scope(request, honour_preview=honour_preview)
    if scope is None:
        return queryset
    in_scope = EquipmentReservation.objects.filter(scope)
    return queryset.filter(pk__in=in_scope.values("pk"))


def manages_equipment(request: HttpRequest, *, honour_preview: bool = False) -> bool:
    """True when this request manages some equipment: the Reservations Bookings tab's staff view (#627).

    A full admin (``view_as`` aware), an EQUIPMENT capability holder, or a member who leads or
    staffs a guild that owns equipment, or holds an equipment staff row. A guild lead whose
    guild owns nothing manages no equipment. ``honour_preview`` drops a
    capability the viewer is previewing away.
    """
    from membership.models import AdminCapability, Equipment

    view_as = getattr(request, "view_as", None)
    if (view_as is not None and view_as.is_admin) or _capability_counts(
        request, AdminCapability.Capability.EQUIPMENT, honour_preview=honour_preview
    ):
        return True
    member = _editing_member(request)
    if member is None:
        return False
    return Equipment.objects.filter(
        Q(guild__guild_lead=member) | Q(guild__staff_memberships__member=member) | Q(staff_memberships__member=member)
    ).exists()


def creatable_equipment_kinds(request: HttpRequest) -> list[str]:
    """The :class:`Equipment.Kind` values this request may create, in choice order.

    Every kind for a full admin (``view_as``-aware, as today) or an EQUIPMENT holder;
    rooms and spaces only for a Space Manager (#502: they add the loading dock, never a
    tool); an empty list for everyone else. Guild leads and per-equipment managers edit
    and run equipment they manage but do not create it (locked decision #3). The
    capability legs are preview-independent, matching :func:`can_manage_equipment` and
    the house capability gates: they read the request's actual linked member.
    """
    from membership.models import AdminCapability, Equipment

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return list(Equipment.Kind.values)
    actual_member: Member | None = getattr(request.user, "member", None)
    if actual_member is None:
        return []
    if actual_member.has_admin_capability(AdminCapability.Capability.EQUIPMENT):
        return list(Equipment.Kind.values)
    if actual_member.has_admin_capability(AdminCapability.Capability.SPACE_MANAGER):
        return [Equipment.Kind.ROOM, Equipment.Kind.SPACE]
    return []


def can_create_equipment(request: HttpRequest) -> bool:
    """True when this request may create equipment of any kind — see :func:`creatable_equipment_kinds`."""
    return bool(creatable_equipment_kinds(request))


class EventCreateMode(TextChoices):
    """What saving a new Calendar event does for this request: :func:`event_create_mode`."""

    DIRECT = "direct", "Publishes directly"
    REVIEW = "review", "Reviewed first"


def can_administer_events(request: HttpRequest) -> bool:
    """True when this request runs the Calendar's events site-wide.

    A full admin (``view_as``-aware, as every helper here) or a Calendar Administrator
    (``EVENTS_APPROVER``). The capability leg is preview-independent, matching
    :func:`creatable_equipment_kinds` and the house capability gates: it reads the
    request's actual linked member.
    """
    from membership.models import AdminCapability

    view_as = getattr(request, "view_as", None)
    if view_as is not None and view_as.is_admin:
        return True
    actual_member: Member | None = getattr(request.user, "member", None)
    return actual_member is not None and actual_member.has_admin_capability(AdminCapability.Capability.EVENTS_APPROVER)


def event_create_mode(request: HttpRequest) -> EventCreateMode | None:
    """How this request's new Calendar event goes out, or None when it may not add one.

    ``DIRECT`` for :func:`can_administer_events`: the event publishes (or schedules) on
    save. ``REVIEW`` for a "Can create events" holder (``EVENT_CREATOR``, read off the
    actual member like the other capability legs): the event enters the review queue and
    an administrator's approval is what announces it. The grant bypasses the site's
    member-event policy, which keeps governing everyone else through the propose page.
    """
    from membership.models import AdminCapability

    if can_administer_events(request):
        return EventCreateMode.DIRECT
    actual_member: Member | None = getattr(request.user, "member", None)
    if actual_member is not None and actual_member.has_admin_capability(AdminCapability.Capability.EVENT_CREATOR):
        return EventCreateMode.REVIEW
    return None


def can_create_events(request: HttpRequest) -> bool:
    """True when this request may add a Calendar event at all — see :func:`event_create_mode`."""
    return event_create_mode(request) is not None


def is_own_open_proposal(request: HttpRequest, event: CommunityEvent) -> bool:
    """True when ``event`` is this user's own proposal still in the review loop.

    The row :func:`can_edit_event` lets its author reopen whatever their role: submitted by
    them and Pending or Changes requested. Read off the actual user, like the photo delete
    endpoint it was lifted from; a published or declined proposal is no longer theirs to edit.
    """
    from membership.models import CommunityEvent

    user = request.user
    if not user.is_authenticated or event.submitted_by_id is None:
        return False
    return event.submitted_by_id == user.pk and event.moderation_state in (
        CommunityEvent.ModerationState.PENDING,
        CommunityEvent.ModerationState.CHANGES_REQUESTED,
    )


def can_edit_class(request: HttpRequest, offering: ClassOffering) -> bool:
    """True when this request may edit the class offering.

    Editors are admins, the lead or any staff member of the class's category's
    guild, or the class's own instructor.
    """
    if is_effective_staff(request):
        return True
    member = _editing_member(request)
    if member is None:
        return False
    guild = offering.category.guild
    if guild is not None and (guild.guild_lead_id == member.pk or guild.is_staffed_by(member)):
        return True
    return offering.teaches(member)


def can_print_class_marketing(request: HttpRequest, offering: ClassOffering) -> bool:
    """True when this request may open the class's printable flyer and QR downloads.

    The class decides when its marketing unlocks (``ClassOffering.marketing_unlocked``:
    published, the end of the review pipeline). An admin may still open a draft's flyer to
    see what will print. Like every helper here this honors ``view_as`` preview, so an
    admin previewing as an instructor sees the lock the instructor sees. This is the second
    gate: callers check :func:`can_edit_class` first, so a stranger still gets the plain
    "no access" refusal rather than a hint about publication.
    """
    if offering.marketing_unlocked:
        return True
    view_as = getattr(request, "view_as", None)
    return view_as is not None and view_as.is_admin


def can_edit_event(request: HttpRequest, event: CommunityEvent) -> bool:
    """True when this request may edit the community event.

    The one answer the composer (``event_edit``), the "Edit event" affordance, the QR
    download and the photo delete endpoint share, so none of them can drift from who may
    actually save it. The author of their own open proposal always may
    (:func:`is_own_open_proposal`), and so may whoever :func:`can_administer_events` (an
    admin or a Calendar Administrator manages every event, guild ones included). Otherwise
    a guild event defers to :func:`can_edit_guild` (lead / staff / admin) and a site-wide
    one is closed. Honors ``view_as`` preview like the other helpers.
    """
    if is_own_open_proposal(request, event) or can_administer_events(request):
        return True
    guild = event.guild
    return guild is not None and can_edit_guild(request, guild)


def can_edit_calendar_entry(request: HttpRequest, entry: CalendarEvent) -> bool:
    """True when this request may edit an event made in Google Calendar, which makes it a portal event (#1953).

    Whoever :func:`can_administer_events`, plus a guild's own leadership (:func:`can_edit_guild`)
    for an event on that guild's calendar. Never a class date, and never an event the calendar
    shows only as busy: what it is called is private.
    """
    from membership.models import CalendarEvent

    if entry.source == CalendarEvent.Source.CLASSES or entry.is_busy_only:
        return False
    if can_administer_events(request):
        return True
    guild = entry.guild
    return guild is not None and can_edit_guild(request, guild)


def editable_meeting_scopes(request: HttpRequest) -> tuple[list[Guild], bool]:
    """The guilds this request may edit (name-ordered) plus council editability, cheaply.

    The bulk companion to :func:`can_edit_guild` for surfaces that need every editable scope
    at once (the event and wiki guild pickers): two queries instead of one per guild, same
    answers. An admin edits everything; otherwise the member's led/staffed guilds are
    editable, and holding lead/staff authority in ANY guild grants the space-wide scope.
    """
    from membership.models import Guild

    if is_effective_staff(request):
        return list(Guild.objects.order_by("name")), True
    member = _editing_member(request)
    if member is None:
        return [], False
    guilds = list(member.staffed_guilds.order_by("name"))
    return guilds, bool(guilds)


def can_edit_category(request: HttpRequest, category: Category) -> bool:
    """True when this request may edit the category — its guild's lead, or staff.

    A category with no guild can only be edited by admins.
    """
    guild = category.guild
    if guild is not None:
        return can_edit_guild(request, guild)
    return is_effective_staff(request)


# --- Wiki (member wiki, specs A and D) -------------------------------------------------
#
# ``can_moderate_wiki_page`` is spec D's (brief §9.1). A shipped a private, D-shaped
# stand-in (``_can_moderate_wiki_page``) because its own archived-page leg needed one
# before D landed; D deletes that and lands the public pair here, so there is exactly one
# definition and every template affordance and every view gate in both specs reads it.


def can_moderate_wiki_scope(request: HttpRequest, guild: Guild | None) -> bool:
    """True when this request may moderate wiki pages in ``guild`` (None = space wide).

    The page-less twin of :func:`can_moderate_wiki_page`, for the one moment there is no
    page yet: spec D's safety gate has to decide whether a member may publish an Official
    page *before* it creates one. Both read the same two legs, so the gate and the
    afterwards-affordance can never disagree.
    """
    if is_effective_staff(request):
        return True
    return guild is not None and can_edit_guild(request, guild)


def can_moderate_wiki_page(request: HttpRequest, page: WikiPage) -> bool:
    """True for an effective admin, or for the page's own guild lead or any staff role.

    Page-scoped rather than request-scoped, and that is the whole point: a guild lead must
    be able to archive a bad page in their own guild without pulling in an admin, and
    :func:`is_effective_staff` alone cannot express that. ``can_edit_guild`` already covers
    co-lead, secretary, treasurer and orientor. A space-wide page (``guild`` is None) is
    moderatable by admins only.
    """
    if page.admins_only_edit:
        # An admins-only page is archived and restored by admins only, as it is edited (#1076).
        return _is_effective_admin(request)
    return can_moderate_wiki_scope(request, page.guild)


def moderatable_wiki_scopes(request: HttpRequest) -> tuple[list[Guild], bool]:
    """The guilds whose wiki pages this request may moderate, plus space-wide access.

    Reuses :func:`editable_meeting_scopes`'s cheap two-query guild list but deliberately
    REPLACES its council boolean: that helper grants the council scope to anyone holding
    lead or staff authority in ANY guild, which is right for meetings and would hand every
    guild lead the whole site-wide wiki. Space-wide pages are admin only.
    """
    guilds, _council = editable_meeting_scopes(request)
    return guilds, is_effective_staff(request)


def _is_own_unpublished_proposal(request: HttpRequest, page: WikiPage) -> bool:
    """True when this request belongs to the author of a page still held for a read.

    The carve-out spec D's decline loop needs (D21). Narrow on purpose: the page must be
    unpublished, un-archived, and this request's own active member must be its
    ``created_by``. An archived proposal is not included — restoring one is a moderator's
    act, not the author's.
    """
    from membership.models import Member

    if page.is_published or page.archived_at is not None or page.created_by_id is None:
        return False
    member = _editing_member(request)
    return member is not None and member.pk == page.created_by_id and member.status == Member.Status.ACTIVE


def can_edit_wiki_page(request: HttpRequest, page: WikiPage) -> bool:
    """True when this request may edit the page's title, body, facts, and attachments.

    ``admins_only_edit`` pages (#1076): effective admins only, checked before everything else,
    so neither guild leadership nor an author carve-out reaches them.

    ``OFFICIAL`` pages: an effective admin, or the page's own guild lead or staff (a guild
    officer, ADR 0004); a space-wide Official page is admin only. Anyone else sees no edit
    affordance at all, not a disabled one. An archived page: ``can_moderate_wiki_page``
    only — nothing about archiving requires a page to be locked to every plain member
    forever, but members cannot delete and cannot resurrect one either. Everything else:
    any ACTIVE member, live, with no approval queue (the locked "who may edit" rule).

    This is also the gate on the three micro-contribution routes — quick tip, quick
    photo, and the editor's image upload (brief §9.3). The tip route writes the body
    through ``apply_edit``, so gating it on membership alone would put two write
    affordances at the bottom of an Official page.

    **An unpublished proposal is always editable by its own author** (spec D's D21),
    whatever its status. Spec D's safety gate saves a member's Safety page
    ``is_published=False`` with ``status=OFFICIAL`` for a lead to read, and declining it
    asks the author to change something — so without this carve-out the author is locked
    out of the very draft they were just asked to fix, which is a dead end wearing a
    friendly note. Publishing is still gated on ``can_moderate_wiki_page``; only editing
    is opened, and the moment it is published the ordinary Official rule applies again.

    **A held-back page is invisible here too.** If the gate only filtered the listings,
    every write route would still answer a crafted URL and it would be decoration. Note
    where that leg actually bites: OFFICIAL returns above it, so a held Official page is
    settled by the earlier rule. What it gates is a held COMMUNITY or guild-verified
    page, whose author and whose guild lead/staff keep their edit right.
    The check lives HERE and not in each view for brief §3's named reason: v1.39.0 gated
    ``/register/<key>/`` while every register kept its own URL, so a member loading
    ``/finance/`` got a 200 and the full financials. Every alternate path to a page needs
    the same gate, so it belongs on the one function every path already calls — including
    the ones spec D adds on top of A's merged main.
    """
    from membership.models import Member, WikiPage

    # OFFICIAL is checked FIRST, so an archived Official page takes the Official rule (its own
    # guild's lead and staff, or an admin) rather than falling through to the archived leg,
    # and the author carve-out below sits inside this branch, so an archived proposal stays
    # moderators only.
    if page.admins_only_edit:
        # The narrowest lock (#1076): admins only, ahead of every other leg, guild leadership included.
        return _is_effective_admin(request)
    if page.status == WikiPage.Status.OFFICIAL:
        if _is_own_unpublished_proposal(request, page):
            return True
        # An admin, or the page's own guild lead or staff (a guild officer, ADR 0004).
        return can_moderate_wiki_page(request, page)
    if page.archived_at is not None:
        return can_moderate_wiki_page(request, page)
    member = _editing_member(request)
    if member is None or member.status != Member.Status.ACTIVE:
        return False
    if not page.is_published:
        # visible_for() is the same predicate in bulk; asking it for one row keeps the
        # listing filter and the write gate provably in step.
        return WikiPage.objects.visible_for(request).filter(pk=page.pk).exists()
    return True


def can_verify_wiki_page(request: HttpRequest, page: WikiPage) -> bool:
    """True when this request may stand behind the page with a green check.

    An OFFICIAL page is never verifiable, by anyone — this guard runs first, before any
    authority test. Otherwise: a guild-scoped page defers to :func:`can_edit_guild`
    (lead, every staff role, orientors included via the staff-role fold-in), and a
    space-wide page takes an admin (:func:`is_effective_staff`).

    **A tool's own ``EquipmentStaffMembership`` orientors are deliberately NOT admitted
    here.** Brief section 9.1 rules that "equipment orientors who are not guild staff stay
    deferred", and spec B section 10 records the same. An earlier revision of this helper
    shipped that leg anyway, which had two costs: it disagreed with spec B's tab-level
    bulk shortcut (``can_edit_guild`` only), so the guild tab hid a Verify button the page
    would have honored; and ``_wiki_role_label`` recognized neither guild role for such a
    verifier, freezing the page's permanent credit line to "Admin" for somebody who is
    not one. Restoring it is one ``or`` clause, and section 10 says what has to be true
    first.
    """
    from membership.models import WikiPage

    if page.status == WikiPage.Status.OFFICIAL:
        return False
    guild = page.guild
    if guild is not None:
        return can_edit_guild(request, guild)
    return is_effective_staff(request)


def visible_wiki_pages(request: HttpRequest) -> WikiPageQuerySet:
    """The pages this request may see in listings and search — a FILTER, not a check.

    Views ask for this and render what comes back, so a view that forgets to gate shows
    too little, never too much.
    """
    from membership.models import WikiPage

    return WikiPage.objects.visible_for(request)


def editable_wiki_scopes(request: HttpRequest) -> tuple[list[Guild], bool]:
    """(guilds this request may scope a page to, may-create-space-wide) in two queries.

    The bulk companion for the New-page scope picker, mirroring
    :func:`editable_meeting_scopes`. Every active member may create a space-wide page
    and a page in any guild they have joined; an admin gets every guild.
    """
    from membership.models import Guild, Member

    if is_effective_staff(request):
        return list(Guild.objects.order_by("name")), True
    member = _editing_member(request)
    if member is None or member.status != Member.Status.ACTIVE:
        return [], False
    # Member.joined_guilds is this query, name-ordered. No .distinct() needed:
    # GuildMembership carries uq_guildmembership_guild_member.
    return list(member.joined_guilds), True
