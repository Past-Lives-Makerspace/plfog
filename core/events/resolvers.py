"""Recipient resolvers — role × scope (design §3, Decisions 2 + 7).

Each resolver maps an event's ``context`` to ``[(User, reason)]`` where ``reason``
records the role / why (used by templates and digests). This is the single tested
home that replaces the ~25 ad-hoc recipient resolutions across the app.

Every send site reaches these through :func:`core.events.emit.emit`, which asks the
event's resolver who to reach and then each person's own switches (#524 retired the
last fixed staff address lists: ``classes.emails._admin_recipients`` and friends).

Members are mapped to Users via :func:`_member_user`, which returns the linked
``User`` only when it carries a usable email — members without a usable account or
email are dropped (they cannot receive a per-recipient channel).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from typing import TYPE_CHECKING, Any, Protocol

from django.conf import settings

from core.events.registry import EmailDelivery, Recipients, get_event

if TYPE_CHECKING:
    from datetime import datetime

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from core.models import EventDelivery

    from membership.models import Guild, Member, OrientationBooking


# A resolved recipient: the User and a short human reason for why they're included.
Recipient = tuple["User", str]


class ResolverFn(Protocol):
    """A recipient resolver: ``context`` mapping → list of ``(User, reason)``."""

    def __call__(self, context: dict[str, Any]) -> list[Recipient]: ...


# --- Member → User mapping ---------------------------------------------------


def _member_user(member: Member, reason: str) -> Recipient | None:
    """Map a Member to a ``(User, reason)`` recipient, or ``None`` if unusable.

    A member can only receive a per-recipient channel when they have a linked
    ``User`` that carries a usable email (login + email both hang off the User).
    Unlinked members (Airtable-imported, never signed up) and linked-but-emailless
    accounts are dropped — they have nowhere to deliver to.
    """
    user = member.user
    if user is None or not user.pk:
        return None
    if not (user.email or "").strip():
        return None
    return (user, reason)


def _dedupe(recipients: Sequence[Recipient | None]) -> list[Recipient]:
    """Drop ``None`` entries and de-duplicate by user pk, keeping first reason."""
    out: list[Recipient] = []
    seen: set[int] = set()
    for recipient in recipients:
        if recipient is None:
            continue
        user, _reason = recipient
        if user.pk in seen:
            continue
        seen.add(user.pk)
        out.append(recipient)
    return out


def _members_to_recipients(members: list[Member], reason: str) -> list[Recipient]:
    return _dedupe([_member_user(m, reason) for m in members])


# --- Context accessors (fail loudly per CLAUDE.md error-handling rules) -------


def _require(context: dict[str, Any], key: str) -> Any:
    """Fetch a required context value, raising loudly when absent.

    Per the project's fail-loudly rule, a resolver that needs (say) a ``guild``
    must be given one — a missing key is a programming error at the call site,
    not a silently-empty audience.
    """
    return context[key]


# --- Role × scope resolvers (§3) ---------------------------------------------


def fog_admins(context: dict[str, Any]) -> list[Recipient]:
    """GLOBAL — site-wide admin mail (all approvals, billing, validation, new-member).

    = every Member with the Admin FOG role, unioned with any addresses configured
    via ``CLASS_ADMIN_NOTIFY_EMAILS`` (mapped to their owning User where one
    exists). An address with no account is dropped: it has no switches to obey.
    Guild leads do NOT get global admin mail (Decision 2).
    """
    from allauth.account.models import EmailAddress
    from django.contrib.auth.models import User

    from membership.models import Member

    admins = list(Member.objects.filter(fog_role=Member.FogRole.ADMIN).select_related("user"))
    recipients: list[Recipient | None] = [_member_user(m, "fog_admin") for m in admins]

    raw = getattr(settings, "CLASS_ADMIN_NOTIFY_EMAILS", "") or ""
    for chunk in raw.split(","):
        email = chunk.strip()
        if not email:
            continue
        address = EmailAddress.objects.filter(email__iexact=email).select_related("user").first()
        user: User | None = address.user if address is not None else None
        if user is None:
            user = User.objects.filter(email__iexact=email).first()
        if user is not None and user.pk and (user.email or "").strip():
            recipients.append((user, "fog_admin_configured"))
    return _dedupe(recipients)


def guild_leadership(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — the guild's lead plus every staff member (deduped).

    Used for both email and in-app (fixes the orientation asymmetry, audit-D §3).
    Reuses :meth:`membership.models.Guild.leadership_members`. An explicit ``None``
    guild resolves to nobody (the composed resolvers route that case elsewhere, e.g. a
    lead-less class review goes to the CMS Administrators), while a missing ``guild``
    key still fails loudly (a programming error).
    """
    guild: Guild | None = _require(context, "guild")
    if guild is None:
        return []
    return _members_to_recipients(guild.leadership_members(), "guild_leadership")


def guild_leadership_or_admins(context: dict[str, Any]) -> list[Recipient]:
    """UNION — the in-context guild's leadership PLUS every FOG admin (deduped).

    The single-stage routing audience for a member's event proposal (§7): a guild
    event routes to that guild's lead + staff *and* any admin; a site-wide proposal
    (``context["guild"]`` is ``None``) resolves to admins only, because
    :func:`guild_leadership` returns ``[]`` for a null guild. Composes the two existing
    resolvers exactly as :func:`release_audience` composes its members.
    """
    return _dedupe([*guild_leadership(context), *fog_admins(context)])  # type: ignore[list-item]


# --- Capability-scoped resolvers (§ admin capabilities) ----------------------


def _capability_recipients(capability: str) -> list[Recipient]:
    """Every member holding ``capability`` — the sole recipients of its notifications.

    A capability is the master switch: holding it both routes the matching approval/alert
    notifications here AND grants the action. A ``fog_role=ADMIN`` member who does NOT hold
    the capability receives nothing — they can self-grant it on their member page if they
    want in. Holders are tagged ``capability:<name>`` so the settings page can badge the row.
    """
    from membership.models import Member

    holders = list(Member.objects.filter(admin_capabilities__capability=capability).select_related("user").distinct())
    return _members_to_recipients(holders, f"capability:{capability}")


def class_approvers(context: dict[str, Any]) -> list[Recipient]:
    """CMS Administrators — holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.CLASS_APPROVER)


def guild_class_reviewers(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — who reviews a class for ``context["guild"]`` (#816).

    The guild's lead plus the staff marked Class Reviewer, a reviewer who teaches the class
    included (:meth:`Guild.class_reviewers`, #883). Plain staff are not asked. A ``None``
    guild resolves to nobody; a missing ``guild`` key fails loudly (a programming error at
    the emit site).
    """
    guild: Guild | None = _require(context, "guild")
    if guild is None:
        return []
    return _members_to_recipients(guild.class_reviewers(), "guild_class_reviewer")


def guild_leadership_or_class_approvers(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — a guild's class reviewers when it has a guild, else the CMS Administrators.

    A guild-led class routes to that guild's lead and Class Reviewers ONLY (via
    :func:`guild_class_reviewers`); a lead-less category (``context["guild"]`` is ``None``)
    routes to :func:`class_approvers`. This is composition, not the union
    :func:`guild_leadership_or_admins` performs — a guild-led review never also blasts
    every admin. A missing ``guild`` key still fails loudly (a programming error).
    """
    guild: Guild | None = _require(context, "guild")
    if guild is not None:
        return guild_class_reviewers(context)
    return class_approvers(context)


def space_approvers(context: dict[str, Any]) -> list[Recipient]:
    """Space & Cubby Administrators — holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.SPACE_APPROVER)


def equipment_managers(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — the people who run the in-context equipment, else the Equipment Administrators.

    The item's own staff rows (tagged ``equipment_staff``) plus the owning guild's
    leadership (``guild_leadership``), deduped keeping the first reason. A personal slot
    in context narrows that to the orientor the member booked plus the owning guild's
    lead (mirrors :func:`guild_orienters`). Only when that audience is empty (no staff
    rows and no guild leadership) does it fall back to the EQUIPMENT capability holders
    (``capability:equipment``), so a request never goes to nobody (#746). The test is
    "no reachable recipient": a manager with no login account counts as nobody. Holding
    the capability alone never puts someone on another manager's equipment. A missing
    ``equipment`` key fails loudly.
    """
    from membership.models import AdminCapability

    equipment = _require(context, "equipment")
    slot = context.get("slot")
    managers: list[Recipient]
    if slot is not None and slot.orienter_id is not None and slot.orienter is not None:
        managers = _members_to_recipients([slot.orienter], "equipment_staff")
        if equipment.guild is not None and equipment.guild.guild_lead is not None:
            managers += _members_to_recipients([equipment.guild.guild_lead], "guild_leadership")
    else:
        staff_members = [staff.member for staff in equipment.staff_memberships.select_related("member__user")]
        managers = _members_to_recipients(staff_members, "equipment_staff")
        if equipment.guild is not None:
            managers += _members_to_recipients(equipment.guild.leadership_members(), "guild_leadership")
    if managers:
        return _dedupe(managers)
    return _capability_recipients(AdminCapability.Capability.EQUIPMENT)


def discount_approvers(context: dict[str, Any]) -> list[Recipient]:
    """Discount Code Administrators — holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.DISCOUNT_APPROVER)


def events_approvers(context: dict[str, Any]) -> list[Recipient]:
    """Calendar Administrators — holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.EVENTS_APPROVER)


def guild_leadership_or_events_approvers(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — a guild's leadership when present, else the Calendar Administrators.

    The proposal-queue audience for a Community Calendar event: a guild-scoped proposal
    routes to that guild's lead + staff ONLY; a site-wide proposal (``context["guild"]``
    is ``None``) routes to :func:`events_approvers`. Same
    composition shape as :func:`guild_leadership_or_class_approvers`.
    """
    guild: Guild | None = _require(context, "guild")
    if guild is not None:
        return guild_leadership(context)
    return events_approvers(context)


def billing_approvers(context: dict[str, Any]) -> list[Recipient]:
    """Billing Administrators — holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.BILLING_APPROVER)


def webmasters(context: dict[str, Any]) -> list[Recipient]:
    """Webmasters, who hear when an automation fails. Holders only; a plain admin gets nothing until granted."""
    from membership.models import AdminCapability

    return _capability_recipients(AdminCapability.Capability.WEBMASTER)


def refund_authority(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — everyone who may issue a refund: fog admins OR ``REFUNDS`` holders.

    Exactly the set ``hub.view_as.refund_authority_required`` admits, so the
    "paid registrations need refunds" notice reaches the people who can act on it.
    Unlike the other capability audiences this is a union with the Admin role: the
    capability was backfilled only for the admins of that day, so "admins hold every
    capability" is not reliable. Deduped on the User.
    """
    from membership.models import AdminCapability, Member

    admins = list(Member.objects.filter(fog_role=Member.FogRole.ADMIN).select_related("user"))
    return _dedupe(
        [_member_user(m, "fog_admin") for m in admins]
        + list(_capability_recipients(AdminCapability.Capability.REFUNDS))
    )


def guild_lead(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — the lead only (staff excluded), for lead-only events."""
    guild: Guild = _require(context, "guild")
    lead = guild.guild_lead
    if lead is None:
        return []
    return _members_to_recipients([lead], "guild_lead")


def guild_lead_or_class_approvers(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — the guild's lead, or the CMS Administrators when there is no guild or no lead (#1186).

    Who hears that an instructor moved a live class's dates. Composition, never a union: a
    guild-led class tells its lead alone, and only a class with no lead reaches the CMS
    Administrators (:func:`class_approvers`). A missing ``guild`` key fails loudly.
    """
    guild: Guild | None = _require(context, "guild")
    if guild is not None and guild.guild_lead is not None:
        return guild_lead(context)
    return class_approvers(context)


def guild_lead_and_co_leads(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — the lead plus every staff member holding the Co-Lead role, Active only (#1134).

    Who hears that a guild orientation was confirmed. Other staff (Orientors, secretaries,
    treasurers) are not asked; a member who is not Active, or has no account, is skipped. The
    sender leaves out whoever runs or confirmed the orientation. A missing ``guild`` key fails loudly.
    """
    from membership.models import GuildStaffMembership, Member

    guild: Guild = _require(context, "guild")
    leaders: list[Member] = []
    if guild.guild_lead is not None:
        leaders.append(guild.guild_lead)
    rows = guild.staff_memberships.select_related("member__user").filter(role=GuildStaffMembership.Role.CO_LEAD)
    leaders += [row.member for row in rows]
    return _members_to_recipients([m for m in leaders if m.status == Member.Status.ACTIVE], "guild_lead_or_co_lead")


def guild_members(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — every active member who has joined the guild (Decision 4).

    The audience for a guild announcement: everyone in the guild's roster, addressed
    via their linked User. Unlike :meth:`membership.models.Guild.roster_members` this
    is NOT directory-privacy filtered — a directory-hidden member still belongs to the
    guild and still gets the guild's announcements (privacy governs the public roster,
    not whether you hear from your own guild). A guild with no members resolves to no
    recipient.
    """
    from membership.models import Member

    guild: Guild = _require(context, "guild")
    members = list(
        Member.objects.filter(
            guild_memberships__guild=guild,
            status=Member.Status.ACTIVE,
        )
        .select_related("user")
        .distinct()
    )
    return _members_to_recipients(members, "guild_member")


def guild_orienters_or_equipment_managers(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — who hears about an orientation request, for either owner type.

    The one ``orientation_requested`` audience, for the email and the bell alike (the
    ``guild_leadership_or_class_approvers`` precedent — composition, never a union):

    * equipment-owned: :func:`equipment_managers` (the item's managers plus its guild's
      leadership, with its own personal-slot narrowing and an Equipment Administrator
      fallback only for equipment nobody runs);
    * guild-owned: :func:`guild_request_orientors`, the Orientors who act on it (#1127).

    It decides who is told, never who may act: confirming, declining and opening a booking
    are :meth:`membership.models.OrientationBooking.may_be_run_by` and the hub's gate.
    A context carrying neither ``equipment`` nor ``guild`` fails loudly in the delegated
    resolver.
    """
    if context.get("equipment") is not None:
        return equipment_managers(context)
    return guild_request_orientors(context)


def guild_request_orientors(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — who is told about a guild orientation request and its messages (#1127).

    * a personal slot: the Orientor the member booked, alone, while they still run this
      guild's orientations (:meth:`membership.models.Guild.orientor_ids`). Leaving the
      staff keeps their booked slots, so after that the slot is treated as shared;
    * a shared slot, a member's proposed time or no slot in context: every Active staff
      member holding the Orientor role.

    The guild lead and Co-Leads hear about the outcome instead (``orientation.confirmed_to_lead``).
    A request is never unheard: when that audience reaches nobody (no Orientor, or none
    with an account) it goes to the guild lead, and with no reachable lead either to the
    whole :func:`guild_leadership`. A missing ``guild`` key fails loudly.
    """
    from membership.models import GuildStaffMembership, Member

    guild: Guild = _require(context, "guild")
    slot = context.get("slot")
    if (
        slot is not None
        and slot.orienter_id is not None
        and slot.orienter is not None
        and slot.orienter_id in guild.orientor_ids()
    ):
        orientors = _members_to_recipients([slot.orienter], "guild_orienter")
    else:
        rows = guild.staff_memberships.select_related("member__user").filter(
            role=GuildStaffMembership.Role.ORIENTER, member__status=Member.Status.ACTIVE
        )
        orientors = _members_to_recipients([row.member for row in rows], "guild_orienter")
    if orientors:
        return orientors
    lead = guild_lead(context)
    if lead:
        return lead
    return guild_leadership(context)


def guild_orienters(context: dict[str, Any]) -> list[Recipient]:
    """GUILD-SCOPED — the lead plus members holding the ORIENTER staff role.

    Used for "an orientation needs a runner" fan-out (Decision 7): every orientor
    is pinged, not just the lead. The lead is always included (the lead can run
    orientations and carries full authority).

    Personal-slot scoping: when the context carries a ``slot`` with an ``orienter``,
    the audience narrows to that orientor + the guild lead (deduped) — the request
    belongs to the person the member booked, with the lead kept in the loop.
    """
    from membership.models import GuildStaffMembership

    guild: Guild = _require(context, "guild")
    slot = context.get("slot")
    if slot is not None and slot.orienter_id is not None and slot.orienter is not None:
        scoped: list[Member] = [slot.orienter]
        lead = guild.guild_lead
        if guild.guild_lead_id is not None and lead is not None and guild.guild_lead_id != slot.orienter_id:
            scoped.append(lead)
        return _members_to_recipients(scoped, "guild_orienter")
    members: list[Member] = []
    seen: set[int] = set()
    if guild.guild_lead_id is not None and guild.guild_lead is not None:
        members.append(guild.guild_lead)
        seen.add(guild.guild_lead_id)
    orienter_staff = guild.staff_memberships.select_related("member").filter(role=GuildStaffMembership.Role.ORIENTER)
    for staff in orienter_staff:
        if staff.member_id not in seen:
            members.append(staff.member)
            seen.add(staff.member_id)
    return _members_to_recipients(members, "guild_orienter")


def orientation_runner(context: dict[str, Any]) -> list[Recipient]:
    """The staffer who actually claimed / ran the orientation (Decision 7).

    Resolves from the booking's ``oriented_by`` member — the person credited with
    running it — fixing the bug where the lead was always mis-credited. Empty when
    no runner has been recorded yet.
    """
    booking: OrientationBooking = _require(context, "booking")
    runner = booking.oriented_by
    if runner is None:
        return []
    return _members_to_recipients([runner], "orientation_runner")


def registrant(context: dict[str, Any]) -> list[Recipient]:
    """The member the event is about (registration, orientation update, tab, …).

    Accepts a ``member`` in context, or a ``booking`` / ``registration`` whose
    ``member`` is used. The single per-member target for confirmations & updates.

    A guest registration (``registration.member is None``) yields no per-user
    recipient — its email is addressed by an explicit ``email_to`` at the call site
    (the dedicated confirmation always went to ``registration.email``), so the in-app
    fan-out correctly finds nobody.
    """
    member = _registrant_member(context)
    if member is None:
        return []
    return _members_to_recipients([member], "registrant")


def _registrant_member(context: dict[str, Any]) -> Member | None:
    if "member" in context:
        return context["member"]
    if "booking" in context:
        return context["booking"].member
    if "registration" in context:
        return context["registration"].member
    raise KeyError("registrant resolver needs one of: member, booking, registration")


def instructor(context: dict[str, Any]) -> list[Recipient]:
    """Every instructor of a class offering, each once (instructor-side notifications, #686).

    ``instructors`` in the context is the list to reach (empty for nobody); ``instructor`` is
    one member, kept for callers that name a single person; otherwise the offering's own list.
    """
    if "instructors" in context:
        members = list(context["instructors"])
    elif "instructor" in context:
        members = [context["instructor"]] if context["instructor"] is not None else []
    else:
        offering = _require(context, "offering")
        members = offering.instructor_list
    if not members:
        return []
    return _members_to_recipients(members, "instructor")


def class_roster(context: dict[str, Any]) -> list[Recipient]:
    """CLASS-SCOPED — every confirmed registrant of a class offering, via their linked member.

    The audience for an instructor's class announcement: everyone holding a CONFIRMED
    registration, addressed through their linked User. A guest registration (no linked
    member) or any non-confirmed status (pending / waitlisted / cancelled / refunded) is
    dropped — only enrolled attendees hear it. A class with no confirmed roster resolves
    to no recipient.
    """
    from classes.models import Registration

    offering = _require(context, "class_offering")
    members = [
        registration.member
        for registration in Registration.objects.filter(
            class_offering=offering,
            status=Registration.Status.CONFIRMED,
            member__isnull=False,
        ).select_related("member__user")
        if registration.member is not None
    ]
    return _members_to_recipients(members, "class_roster")


def next_waitlisted(context: dict[str, Any]) -> list[Recipient]:
    """The next member in line when a waitlist spot opens.

    Accepts an explicit ``member`` (the promoted registrant) in context — the
    caller knows who was next. Empty when none is supplied (no one waitlisted).
    """
    member = context.get("member")
    if member is None:
        return []
    return _members_to_recipients([member], "next_waitlisted")


def tab_member(context: dict[str, Any]) -> list[Recipient]:
    """The member whose billing tab the event concerns (charge, failure, entry)."""
    if "member" in context:
        member = context["member"]
    else:
        tab = _require(context, "tab")
        member = tab.member
    return _members_to_recipients([member], "tab_member")


def invitee(context: dict[str, Any]) -> list[Recipient]:
    """The person being INVITED — addressed by raw email, not a user (Decision 5).

    An invitee has no account yet (that's the point of the invite), so there is no
    ``User`` to fan out in-app to: the invite is an email-only, forced send whose
    recipient is the raw ``invite.email`` carried as the event's ``email_to``. This
    resolver therefore yields NO per-user recipient — the email rides the explicit
    ``email_to`` path in :func:`core.events.emit.emit`. Kept as a named resolver so the
    event is declarative and the audience is documented in the catalogue.
    """
    return []


def lease_tenant(context: dict[str, Any]) -> list[Recipient]:
    """The member tenant of a lease (lease expiring / activated).

    A lease's tenant is a generic FK (Member or Guild); only Member tenants are
    addressable as a recipient — guild-tenant leases resolve to no recipient here
    (a guild broadcast is a separate event).
    """
    from membership.models import Member

    if "member" in context:
        member = context["member"]
    else:
        lease = _require(context, "lease")
        tenant = lease.tenant
        member = tenant if isinstance(tenant, Member) else None
    if member is None:
        return []
    return _members_to_recipients([member], "lease_tenant")


def all_active_members(context: dict[str, Any]) -> list[Recipient]:
    """Every *activated* active member with a usable account — the default broadcast audience.

    Reuses ``core.notifications.active_member_users`` (``member__status="active"``)
    and keeps only Users carrying an email AND who have signed in at least once.

    ACTIVATION GATE (``last_login__isnull=False``): provisioning mints a login-capable
    User for every member, but we never broadcast (site/guild announcements, community
    events) to an account that has never logged in — logging in is what "activates" a
    member. Same rule the voting reminders use (``membership/voting.py``).

    ``context["include_never_logged_in"]`` lifts the gate for one send: a site announcement
    whose sender turned on "Also include members who haven't logged in yet" reaches every
    active member with an email.
    """
    from core.notifications import active_member_users

    users = active_member_users()
    if not context.get("include_never_logged_in"):
        users = users.filter(last_login__isnull=False)
    out: list[Recipient] = []
    seen: set[int] = set()
    for user in users.iterator():
        if user.pk in seen or not (user.email or "").strip():
            continue
        seen.add(user.pk)
        out.append((user, "active_member"))
    return out


def all_guild_leads(context: dict[str, Any]) -> list[Recipient]:
    """CROSS-GUILD — every active guild lead or staffer site-wide.

    The audience for the Guild Lead Meeting. Unlike :func:`guild_leadership` (per-guild,
    reads ``context["guild"]``) this is the union across all guilds and takes no guild —
    that's the whole point of a cross-guild leadership series. Members without a usable
    account/email are dropped like every other resolver.
    """
    from django.db.models import Q

    from membership.models import Member

    leads = (
        Member.objects.active()
        .filter(Q(led_guilds__isnull=False) | Q(guild_staff_roles__isnull=False))
        # ACTIVATION GATE — never broadcast to an account that has never signed in.
        .filter(user__last_login__isnull=False)
        .select_related("user")
        .distinct()
    )
    return _members_to_recipients(list(leads), "all_guild_leads")


def event_audience(context: dict[str, Any]) -> list[Recipient]:
    """The launch-announcement audience for a community event, by scope.

    Mirrors ``CommunityEvent.announce_event_key``: a guild event → the guild's members;
    a leadership meeting → all guild leads; any other site-wide event → all active
    members. Composes the three existing resolvers (like :func:`guild_leadership_or_admins`),
    so one ``event.reminder`` / ``event.happening_now`` key serves all three scopes.

    The activation gate therefore *matches the launch announcement's*, per scope:
    ``all_active_members`` / ``all_guild_leads`` drop never-signed-in accounts, while
    ``guild_members`` keeps a provisioned-but-never-logged-in guild member (deliberate
    parity with ``event.guild_published``).
    """
    from membership.models import CommunityEvent

    guild: Guild | None = _require(context, "guild")  # value may be None (site-wide); missing key is a bug
    if guild is not None:
        return guild_members(context)
    if context["event_type"] == CommunityEvent.EventType.LEAD_MEETING:
        return all_guild_leads(context)
    return all_active_members(context)


def all_voters(context: dict[str, Any]) -> list[Recipient]:
    """Every member eligible to vote — paying active members with a usable account.

    Voting eligibility tracks paying membership (``Member.objects.paying``). New in
    this work for the voting 48h reminder + results emails (Decision 5).
    """
    from membership.models import Member

    # ACTIVATION GATE — a never-signed-in member can't vote and shouldn't be emailed.
    voters = (
        Member.objects.paying()
        .filter(status=Member.Status.ACTIVE, user__last_login__isnull=False)
        .select_related("user")
    )
    return _members_to_recipients(list(voters), "voter")


def everyone_with_login(context: dict[str, Any]) -> list[Recipient]:
    """Every User who has actually signed in at least once (active, usable email).

    Broader than active members: includes anyone with an account regardless of
    membership status, except a guest account made from a class booking (#654):
    release notes are for members. New in this work for the release / changelog
    email (Decision 5).

    ACTIVATION GATE (``last_login__isnull=False``): provisioning mints a login-capable
    User for every member, but a member is only "activated" once they have actually
    signed in. We never broadcast to an account that has never logged in — they have no
    bell to read and didn't ask to hear from us yet. Same rule the voting reminders use.
    """
    from django.contrib.auth.models import User

    from membership.models import Member

    out: list[Recipient] = []
    seen: set[int] = set()
    users = User.objects.filter(is_active=True, last_login__isnull=False).exclude(member__status=Member.Status.GUEST)
    for user in users.iterator():
        if user.pk in seen or not (user.email or "").strip():
            continue
        seen.add(user.pk)
        out.append((user, "has_login"))
    return out


def release_audience(context: dict[str, Any]) -> list[Recipient]:
    """Everyone who should hear about a release (Decision 5).

    The design's audience is ``all_active_members ∪ everyone_with_login ∪ admins``.
    :func:`everyone_with_login` already supersets active members and any admin who can
    log in, but the union is made explicit + deduped here so the audience is robust
    even if an admin's account is somehow inactive (an admin still hears about a
    release). The reason records which membership pulled them in (first wins).
    """
    combined = everyone_with_login(context) + all_active_members(context) + fog_admins(context)
    return _dedupe(combined)  # type: ignore[arg-type]


def single_user(context: dict[str, Any]) -> list[Recipient]:
    """A single explicit User passed in context (e.g. security new-login).

    The event already knows exactly who to notify; this resolver just wraps it.
    """
    user = _require(context, "user")
    if user is None or not user.pk or not (user.email or "").strip():
        return []
    return [(user, "self")]


# --- Member wiki (spec D) ----------------------------------------------------


def wiki_scope_leadership(context: dict[str, Any]) -> list[Recipient]:
    """COMPOSITION — the page's guild leadership, else (or if that guild has none) admins.

    A guild-scoped report reaches the people who actually know the machine; a space-wide
    page, or a dormant guild with no lead and no staff rows, escalates to the FOG admins
    rather than landing nowhere.

    Deliberately NOT :func:`guild_leadership_or_admins`'s union: a Woodworking typo that
    emails six admins trains them to ignore the event, and then the one report that
    mattered goes unread too. Admins still see every report in the queue, which is the
    "admins second" leg of the routing rule.
    """
    guild: Guild | None = _require(context, "guild")
    if guild is not None:
        recipients = guild_leadership(context)
        if recipients:
            return recipients
    return fog_admins(context)


def wiki_page_contributors(context: dict[str, Any]) -> list[Recipient]:
    """Every member who has authored a revision of this page, minus the actor.

    The people who wrote it hear that it was verified — that message is the round's
    retention mechanism. The verifier gets no notification about their own tap, and a page
    whose only author is the verifier resolves to nobody, which is correct rather than a
    bug: emit simply fans out to zero recipients.

    Conflict drafts count. Somebody whose text lost a race still wrote for this page.
    """
    from membership.models import Member

    page = _require(context, "page")
    actor_member_pk = _require(context, "actor_member_pk")
    members = list(
        Member.objects.filter(wiki_revisions__page=page).exclude(pk=actor_member_pk).select_related("user").distinct()
    )
    return _members_to_recipients(members, "wiki_contributor")


# --- Kiln tickets (#691) ------------------------------------------------------


def tour_guides(context: dict[str, Any]) -> list[Recipient]:
    """The facility tour's guide (``context["guide"]``), or the admins when it has none (#948, #949).

    A tour's guide is set when it is booked; it is empty only when that guide's member record
    was deleted. Only an admin can act on a tour with no guide (every Tour Guide sees it on the
    Tours page since #1274, read only), so the admins hear about it rather than every Tour Guide.
    """
    guide: Member | None = _require(context, "guide")
    if guide is not None:
        return _members_to_recipients([guide], "tour_guide")
    return fog_admins(context)


def kiln_crew(context: dict[str, Any]) -> list[Recipient]:
    """The kiln guild's lead and staff (``kiln.access``), or nobody when there is no kiln guild.

    Needs nothing from the context: there is one kiln, found by ``settings.KILN_GUILD_SLUG``.
    """
    from kiln.access import kiln_guild

    guild = kiln_guild()
    if guild is None:
        return []
    return _members_to_recipients(guild.leadership_members(), "kiln_crew")


# --- Registry ----------------------------------------------------------------

_RESOLVERS: dict[Recipients, ResolverFn] = {
    Recipients.FOG_ADMINS: fog_admins,
    Recipients.GUILD_LEADERSHIP: guild_leadership,
    Recipients.GUILD_LEADERSHIP_OR_ADMINS: guild_leadership_or_admins,
    Recipients.CLASS_APPROVERS: class_approvers,
    Recipients.GUILD_LEADERSHIP_OR_CLASS_APPROVERS: guild_leadership_or_class_approvers,
    Recipients.SPACE_APPROVERS: space_approvers,
    Recipients.EQUIPMENT_MANAGERS: equipment_managers,
    Recipients.DISCOUNT_APPROVERS: discount_approvers,
    Recipients.EVENTS_APPROVERS: events_approvers,
    Recipients.GUILD_LEADERSHIP_OR_EVENTS_APPROVERS: guild_leadership_or_events_approvers,
    Recipients.BILLING_APPROVERS: billing_approvers,
    Recipients.WEBMASTERS: webmasters,
    Recipients.REFUND_AUTHORITY: refund_authority,
    Recipients.GUILD_LEAD: guild_lead,
    Recipients.GUILD_LEAD_OR_CLASS_APPROVERS: guild_lead_or_class_approvers,
    Recipients.GUILD_LEAD_AND_CO_LEADS: guild_lead_and_co_leads,
    Recipients.GUILD_MEMBERS: guild_members,
    Recipients.GUILD_ORIENTERS: guild_orienters,
    Recipients.GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS: guild_orienters_or_equipment_managers,
    Recipients.ORIENTATION_RUNNER: orientation_runner,
    Recipients.REGISTRANT: registrant,
    Recipients.INSTRUCTOR: instructor,
    Recipients.CLASS_ROSTER: class_roster,
    Recipients.NEXT_WAITLISTED: next_waitlisted,
    Recipients.TAB_MEMBER: tab_member,
    Recipients.INVITEE: invitee,
    Recipients.LEASE_TENANT: lease_tenant,
    Recipients.ALL_ACTIVE_MEMBERS: all_active_members,
    Recipients.ALL_GUILD_LEADS: all_guild_leads,
    Recipients.EVENT_AUDIENCE: event_audience,
    Recipients.ALL_VOTERS: all_voters,
    Recipients.EVERYONE_WITH_LOGIN: everyone_with_login,
    Recipients.RELEASE_AUDIENCE: release_audience,
    Recipients.SINGLE_USER: single_user,
    Recipients.WIKI_SCOPE_LEADERSHIP: wiki_scope_leadership,
    Recipients.WIKI_PAGE_CONTRIBUTORS: wiki_page_contributors,
    Recipients.KILN_CREW: kiln_crew,
    Recipients.TOUR_GUIDES: tour_guides,
}


def resolve(reference: Recipients, context: dict[str, Any]) -> list[Recipient]:
    """Resolve a recipient reference against an event context.

    Fails loudly if the reference has no registered resolver (a registry wiring
    error), rather than silently returning no recipients.
    """
    return _RESOLVERS[reference](context)


def get_resolver(reference: Recipients) -> ResolverFn:
    """Return the resolver callable for a reference. Raises ``KeyError`` if unknown."""
    return _RESOLVERS[reference]


# --- Still-open checks for digest events (#894) -------------------------------
#
# A digest event's email waits for the 8 AM staff digest, and the digest drops any request
# decided since it was queued. Each digest event registers here how to tell, from the links
# its queued lines carry, which requests are still open. Keyed by event key; a digest event
# with no check fails loudly at the flush.


class OpenCheckFn(Protocol):
    """A still-open check: queued digest rows → the links of those whose request is still open."""

    def __call__(self, rows: list[EventDelivery]) -> set[str]: ...


def open_class_review_urls(rows: list[EventDelivery]) -> set[str]:
    """The class review links whose gate has no decision yet (the gate the request was sent for)."""
    from classes.models import ClassApproval

    return ClassApproval.objects.open_review_urls([row.url for row in rows])


def always_open(rows: list[EventDelivery]) -> set[str]:
    """For a request or notice nothing decides (an instructor made code, a new member): every line goes out."""
    return {row.url for row in rows}


def _open_by_request(open_querysets: Callable[[], dict[str, QuerySet[Any]]]) -> OpenCheckFn:
    """A check reading the request from each row's period (``spacereq:12:submitted`` → request 12).

    ``open_querysets`` maps each period prefix the event emits with to the queryset of its
    still-open requests (built lazily: this module is imported before the models). One
    query per prefix, whatever the number of rows.
    """

    def check(rows: list[EventDelivery]) -> set[str]:
        querysets = open_querysets()
        wanted: dict[str, set[int]] = {}
        for row in rows:
            prefix, pk = row.request_ref.split(":")
            wanted.setdefault(prefix, set()).add(int(pk))
        open_refs = {
            f"{prefix}:{pk}"
            for prefix, pks in wanted.items()
            for pk in querysets[prefix].filter(pk__in=pks).values_list("pk", flat=True)
        }
        return {row.url for row in rows if row.request_ref in open_refs}

    return check


def _space_requests() -> dict[str, QuerySet[Any]]:
    from membership.models import SpaceRequest

    return {"spacereq": SpaceRequest.objects.pending()}


def _submitted_events() -> dict[str, QuerySet[Any]]:
    from membership.models import CommunityEvent

    return {"event": CommunityEvent.objects.awaiting_review()}


def _wiki_reports() -> dict[str, QuerySet[Any]]:
    from membership.models import WikiReport

    return {"wiki_report": WikiReport.objects.open()}


def _wiki_proposals() -> dict[str, QuerySet[Any]]:
    from membership.models import WikiPage

    return {"wiki_proposed": WikiPage.objects.awaiting_publication()}


def _waiting_orientation_requests() -> dict[str, QuerySet[Any]]:
    from membership.models import OrientationBooking

    return {"booking": OrientationBooking.objects.pending()}


def _past_due_cubby_rentals() -> dict[str, QuerySet[Any]]:
    from membership.models import CubbyRental

    return {"cubby_past_due": CubbyRental.objects.filter(status=CubbyRental.Status.PAST_DUE)}


def _owed_tour_credits() -> dict[str, QuerySet[Any]]:
    from django.utils import timezone

    from billing.models import Payout, TourCredit

    # Due ones only (#1896): a snapshot can record one before it falls due, when nothing can be chosen yet.
    owed = TourCredit.objects.filter(
        payout__status=Payout.Status.OWED_MANUALLY,
        payout__paid_by_hand_at__isnull=True,
        payout__due_at__lte=timezone.now(),
    )
    return {"tour_credit_owed": owed}


_OPEN_CHECKS: dict[str, OpenCheckFn] = {
    "class_review_requested": open_class_review_urls,
    "space.lease_requested": _open_by_request(_space_requests),
    "space.cubby_requested": _open_by_request(_space_requests),
    "discount_code.instructor_made": always_open,
    "event.submitted": _open_by_request(_submitted_events),
    "wiki.page_reported": _open_by_request(_wiki_reports),
    "wiki.page_proposed": _open_by_request(_wiki_proposals),
    "cubbies.rental_past_due": _open_by_request(_past_due_cubby_rentals),
    # #1299: dropped once the request is confirmed, declined, cancelled or its time has passed.
    "orientation.waiting_to_lead": _open_by_request(_waiting_orientation_requests),
    # #1311: dropped once the credit is marked paid, or an admin chose to send it through Stripe (#1896).
    "billing.tour_credit_owed_admin": _open_by_request(_owed_tour_credits),
    # #894 part 4: FYI notices (a signup, a booking); nothing decides them.
    "new_member_joined": always_open,
    "equipment.reservation_made": always_open,
}


#: Digest events whose line goes out every morning until its still-open check drops it, not once (#1467).
REPEATS_WHILE_OPEN = frozenset({"orientation.waiting_to_lead", "billing.tour_credit_owed_admin"})

#: A function writing each queued row's digest line body as of the send, by row pk.
LiveBodiesFn = Callable[[list["EventDelivery"], "datetime"], dict[int, str]]


def _waiting_orientation_bodies(rows: list[EventDelivery], now: datetime) -> dict[int, str]:
    from membership.orientations import waiting_digest_bodies

    return waiting_digest_bodies(rows, now)


#: Digest events whose line body is written at send time, not frozen at queue time (#1467).
_LIVE_BODIES: dict[str, LiveBodiesFn] = {
    "orientation.waiting_to_lead": _waiting_orientation_bodies,
}


def digest_bodies(rows: list[EventDelivery], now: datetime) -> dict[int, str]:
    """Every row's digest line body by pk: written now for a :data:`_LIVE_BODIES` event, else as queued.

    One call per live event, whatever the number of rows.
    """
    bodies = {row.pk: row.body for row in rows}
    rows_by_event: dict[str, list[EventDelivery]] = {}
    for row in rows:
        if row.event_key in _LIVE_BODIES:
            rows_by_event.setdefault(row.event_key, []).append(row)
    for event_key, event_rows in rows_by_event.items():
        bodies.update(_LIVE_BODIES[event_key](event_rows, now))
    return bodies


def is_leftover(event_key: str) -> bool:
    """Whether ``event_key``'s queued digest rows outlived its digest: the event now emails at once.

    Rows queued before an event moved from the 8 AM digest to instant (the admins' class
    registration notice, 2026-11-17) still sit PENDING until the next morning. They go out
    then as plain updates, so nobody misses what happened before the deploy.
    """
    return get_event(event_key).email_delivery is not EmailDelivery.DIGEST


def _open_check(event_key: str) -> OpenCheckFn:
    """``event_key``'s still-open check; a leftover row (:func:`is_leftover`) is always included.

    Raises ``KeyError`` for a digest event with no registered check (a registry wiring error).
    """
    if event_key not in _OPEN_CHECKS and is_leftover(event_key):
        return always_open
    return _OPEN_CHECKS[event_key]


def open_request_urls(event_key: str, rows: list[EventDelivery]) -> set[str]:
    """Which of ``rows`` (queued digest lines for ``event_key``) ask about a still-open request, by link.

    Raises ``KeyError`` for a digest event with no registered check (a registry wiring error).
    """
    return _open_check(event_key)(rows)


def is_always_included(event_key: str) -> bool:
    """Whether nothing decides ``event_key``'s requests, so each queued row is its own request.

    Such a request never repeats (no Remind lead), and its link need not be unique to it, since
    no decision is looked up by it. The morning email gives each of these rows its own line. So
    does a leftover row.
    """
    return _open_check(event_key) is always_open


def has_open_check(event_key: str) -> bool:
    """Whether ``event_key`` registers a still-open check (every digest event must)."""
    return event_key in _OPEN_CHECKS
