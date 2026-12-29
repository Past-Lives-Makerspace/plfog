"""The standard member Actions menu (#1889): one set of options wherever a lead or an admin finds a member.

The guild page's Members tab, the Member Directory and Manage Members all render
``hub/partials/_member_actions_menu.html`` from a :class:`MemberMenu`. On the guild page the menu
acts for that guild and is built from the roster row already loaded; on the other two it acts for
every guild the viewer may manage, and ``hub_member_actions`` builds it when the menu opens, so a
page of hundreds of members costs nothing per member.

Fine Member (#1676) is a plain link instead: its form asks for the guild, since who may fine is narrower
than who runs a guild (:func:`membership.permissions.can_fine`), so it never goes through Pick a Guild.

The menu hiding an option is never the gate: every screen it opens keeps its own check. To add an
option that belongs to a guild, add a key to :data:`GUILD_SCREENS`, a field to :class:`MemberMenu`
and its line to the template.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET

from core.htmx import wants_fragment
from membership.guild_roster import GuildRosterRow
from membership.models import Guild, Member, OrientationRecord, OrientationType
from membership.permissions import (
    actionable_members,
    can_edit_guild,
    fining_guilds,
    is_effective_staff,
    manageable_guilds,
    runs_member_actions,
)


def _guild_settings(tab: str) -> Callable[[Guild, int], str]:
    return lambda guild, member_pk: f"{reverse('hub_guild_edit', args=[guild.pk])}?tab={tab}&member={member_pk}"


#: Each guild option's screen for one guild, opened with the member already picked (``?member=``).
GUILD_SCREENS: dict[str, Callable[[Guild, int], str]] = {
    "mark-oriented": lambda guild, member_pk: (
        f"{reverse('hub_guild_detail', args=[guild.slug])}?tab=members&member={member_pk}"
    ),
    "book": lambda guild, member_pk: f"{reverse('hub_orientations')}?view=bookings&guild={guild.pk}&member={member_pk}",
    "cubby": lambda guild, member_pk: f"{reverse('hub_guild_cubbies_rentals', args=[guild.pk])}?member={member_pk}",
    "staff": _guild_settings("staff"),
    "teach": _guild_settings("teachers"),
}


@dataclass(frozen=True)
class GuildOption:
    """One menu option that belongs to a guild: a link for one guild, a guild to pick for several."""

    key: str
    label: str
    member_pk: int
    guilds: list[Guild]

    @property
    def url(self) -> str:
        """The one guild's screen, or "" when the viewer picks the guild first."""
        return GUILD_SCREENS[self.key](self.guilds[0], self.member_pk) if len(self.guilds) == 1 else ""

    @property
    def logo_prefix(self) -> str:
        """The one guild's logo, for the option's icon; "" when the guild has none or is picked first."""
        return (self.guilds[0].logo_prefix or "") if len(self.guilds) == 1 else ""

    @property
    def choice_url(self) -> str:
        """Where the picked guild goes: checks it, then opens its screen."""
        return reverse("hub_member_action_guild", args=[self.member_pk, self.key])

    @property
    def guilds_json(self) -> str:
        """The guilds offered, for the Pick a Guild modal."""
        return json.dumps([{"pk": guild.pk, "name": guild.name} for guild in self.guilds])


@dataclass(frozen=True)
class Removal:
    """One removal in the menu, and the confirm it opens."""

    label: str
    confirm_id: str
    message: str
    url: str


@dataclass(frozen=True)
class MemberMenu:
    """What one viewer may do to one person, in the order the menu lists it."""

    name: str
    email: str
    pk: int | None = None
    mark_oriented: GuildOption | None = None
    #: The guild page opens Mark Oriented in place, on the modal its Members tab already carries.
    marks_in_place: bool = False
    book: GuildOption | None = None
    records: list[Removal] = field(default_factory=list)
    cubby: GuildOption | None = None
    staff: GuildOption | None = None
    teach: GuildOption | None = None
    teacher_removals: list[Removal] = field(default_factory=list)
    fine_url: str = ""
    edit_url: str = ""

    @property
    def edit_label(self) -> str:
        """A user with no member record has nothing but an account to edit."""
        return "Edit" if self.pk is None else "Edit Member"

    @classmethod
    def _build(
        cls,
        request: HttpRequest,
        member: Member,
        guilds: list[Guild],
        *,
        typed_guild_ids: set[int],
        records: Iterable[tuple[Guild, OrientationRecord]],
        teaching_ids: set[int],
        may_fine: bool,
        marks_in_place: bool = False,
    ) -> MemberMenu:
        """The menu over ``guilds``: a guild option with no guild to act on is left out."""

        def option(key: str, label: str, offered: list[Guild]) -> GuildOption | None:
            return GuildOption(key=key, label=label, member_pk=member.pk, guilds=offered) if offered else None

        several_guilds = len(guilds) > 1
        records = list(records)
        teaching = [guild for guild in guilds if guild.pk in teaching_ids]
        return cls(
            name=member.display_name,
            email=member.primary_email,
            pk=member.pk,
            mark_oriented=option("mark-oriented", "Mark Oriented", [g for g in guilds if g.pk in typed_guild_ids]),
            marks_in_place=marks_in_place,
            book=option("book", "Book an Orientation", guilds),
            records=[
                Removal(
                    label=_record_label(guild, record, several=len(records) > 1, several_guilds=several_guilds),
                    confirm_id=f"gm-remove-record-{record.pk}",
                    message=(
                        f"Remove {member.display_name}'s {record.orientation_type.name} orientation"
                        f"{f' for {guild.name}' if several_guilds else ''}? "
                        "A booking they completed still counts."
                    ),
                    url=reverse("hub_guild_orientation_record_remove", args=[guild.pk, record.pk]),
                )
                for guild, record in records
            ],
            cubby=option("cubby", "Assign Cubby", guilds),
            staff=option("staff", "Add to Staff", guilds),
            teach=option("teach", "Approve to Teach", [g for g in guilds if g.pk not in teaching_ids]),
            teacher_removals=[
                Removal(
                    label="Remove from Teachers" + (f": {guild.name}" if several_guilds else ""),
                    confirm_id=f"gm-unteach-{guild.pk}-{member.pk}",
                    message=(
                        f"They will no longer be able to file new classes for {guild.name} while only approved "
                        "teachers can teach. Their classes stay as they are."
                    ),
                    url=reverse("hub_guild_approved_teacher_remove", args=[guild.pk, member.pk]),
                )
                for guild in teaching
            ],
            fine_url=_fine_url(request, member, guilds[0] if marks_in_place else None) if may_fine else "",
            edit_url=reverse("hub_admin_member_edit", args=[member.pk]) if is_effective_staff(request) else "",
        )

    @classmethod
    def for_roster_row(
        cls, request: HttpRequest, guild: Guild, row: GuildRosterRow, *, has_types: bool, may_fine: bool
    ) -> MemberMenu:
        """The menu of one Members tab row, for that guild only, with no query beyond the roster's own.

        ``may_fine`` is :func:`membership.permissions.can_fine` for the guild, asked once for the page.
        """
        return cls._build(
            request,
            row.member,
            [guild],
            typed_guild_ids={guild.pk} if has_types else set(),
            records=[(guild, record) for record in row.records],
            teaching_ids={guild.pk} if row.is_teacher else set(),
            may_fine=may_fine,
            marks_in_place=True,
        )

    @classmethod
    def for_member(cls, request: HttpRequest, member: Member) -> MemberMenu:
        """The menu off a guild page: every guild the viewer may manage, in a fixed number of queries."""
        guilds = list(manageable_guilds(request))
        by_pk = {guild.pk: guild for guild in guilds}
        types = OrientationType.objects.filter(Q(guild__in=by_pk) | Q(equipment__guild__in=by_pk))
        records = (
            OrientationRecord.objects.filter(member=member, orientation_type__in=types)
            .select_related("orientation_type__equipment")
            .order_by("orientation_type__name", "pk")
        )
        return cls._build(
            request,
            member,
            guilds,
            typed_guild_ids={
                guild_id or equipment_guild_id
                for guild_id, equipment_guild_id in types.values_list("guild_id", "equipment__guild_id")
            },
            records=[(by_pk[_owning_guild_id(record.orientation_type)], record) for record in records],
            teaching_ids=set(Guild.objects.filter(approved_teachers=member).values_list("pk", flat=True)),
            may_fine=fining_guilds(request).exists(),
        )

    @classmethod
    def for_user(cls, user: User, *, email: str) -> MemberMenu:
        """A user with no member record (Manage Members): Email and Edit, since the rest needs a member."""
        return cls(
            name=user.get_full_name() or user.username,
            email=email,
            edit_url=reverse("hub_admin_user_edit", args=[user.pk]),
        )


def _fine_url(request: HttpRequest, member: Member, guild: Guild | None) -> str:
    """The fine form with ``member`` picked, and ``guild`` on its own page; "" for someone the form refuses.

    That is anyone not an active member, and the viewer themself.
    """
    own = getattr(request.user, "member", None)
    if own is None or own.pk == member.pk or member.status != Member.Status.ACTIVE:
        return ""
    return f"{reverse('hub_fine_new')}?member={member.pk}" + ("" if guild is None else f"&guild={guild.pk}")


def _owning_guild_id(orientation_type: OrientationType) -> int:
    """The guild behind a type: its own, or its equipment's."""
    if orientation_type.guild_id is not None:
        return orientation_type.guild_id
    equipment = orientation_type.equipment
    assert equipment is not None and equipment.guild_id is not None  # for_member reads only a guild's types
    return equipment.guild_id


def _record_label(guild: Guild, record: OrientationRecord, *, several: bool, several_guilds: bool) -> str:
    """Remove Orientation, naming the type when there are several and the guild when the viewer runs several."""
    if not several:
        return "Remove Orientation"
    name = record.orientation_type.name
    return f"Remove Orientation: {name} ({guild.name})" if several_guilds else f"Remove Orientation: {name}"


def _actionable_member(request: HttpRequest, pk: int) -> Member:
    """The member, when this viewer has the menu (403 otherwise) and can find them on one of its pages (404)."""
    if not runs_member_actions(request):
        raise PermissionDenied
    return get_object_or_404(actionable_members(request).select_related("user"), pk=pk)


@login_required
@require_GET
def hub_member_actions(request: HttpRequest, pk: int) -> HttpResponse:
    """One member's Actions menu, fetched when it opens on the Member Directory or Manage Members.

    It carries the member's email even when they hide it on the directory, so it answers only for
    a member the viewer could act on: anyone for an admin, else a listed member or a follower of a
    guild they run. Opened as a page it lands on the directory.
    """
    member = _actionable_member(request, pk)
    if not wants_fragment(request):
        return redirect("hub_member_directory")
    response = render(
        request, "hub/partials/_member_actions_menu.html", {"menu": MemberMenu.for_member(request, member)}
    )
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def hub_member_action_guild(request: HttpRequest, pk: int, action: str) -> HttpResponse:
    """Pick a Guild's answer: that guild's screen with the member picked, 403 for a guild the viewer does not run."""
    member = _actionable_member(request, pk)
    try:
        guild_pk = int(request.GET.get("guild", ""))
    except ValueError:
        raise Http404("No such guild.") from None
    if action not in GUILD_SCREENS:
        raise Http404("No such action.")
    guild = get_object_or_404(Guild, pk=guild_pk)
    if not can_edit_guild(request, guild):
        raise PermissionDenied
    return redirect(GUILD_SCREENS[action](guild, member.pk))
