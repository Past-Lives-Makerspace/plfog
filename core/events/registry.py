"""Event registry — the catalogue of notifiable events (design §2.1).

Generalizes ``core/triggers.py``. Each :class:`EventType` declares a stable
``key`` (one vocabulary = activity kind + audit label + preference key), a
``label`` / ``description`` / ``category`` for the settings + admin UIs, a named
``recipient`` resolver reference (resolved lazily in :mod:`core.events.resolvers`,
§3), a list of ``channels`` each with a default state (``on`` / ``off`` /
``forced``), and an optional ``activity_kind`` (the :class:`core.models.SiteActivity`
kind written when the event is emitted).

Event **definitions** live here in code (versioned). Event **copy** is DB-backed
and admin-editable in a later phase — Phase 1 carries only the structural spine.

Phase-1 invariant: this registry is SEEDED from the legacy
:data:`core.triggers.TRIGGERS` catalogue so the two vocabularies line up exactly.
The legacy ``core/triggers.py`` stays present and working; nothing here replaces
``dispatch()`` yet.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from collections.abc import Iterable
from enum import Enum
from typing import Protocol, TypeVar

from core import triggers


class Channel(str, Enum):
    """The delivery channels a recipient can receive an event on.

    ``IN_APP`` / ``EMAIL`` / ``PUSH`` wrap the existing mechanisms (the bell, the
    ``core.email.send`` choke-point, ``core/push.py``). ``SCHEDULED_EMAIL`` /
    ``DIGEST`` / ``DISCORD`` are declared now so the interface is stable; their
    adapters are registered shells in Phase 1 and built out in Phase 2.
    """

    IN_APP = "in_app"
    EMAIL = "email"
    PUSH = "push"
    SCHEDULED_EMAIL = "scheduled_email"
    DIGEST = "digest"
    DISCORD = "discord"
    # DISCORD_DM is a per-RECIPIENT channel (the bot DMs each opted-in, linked member),
    # distinct from DISCORD which is a per-event broadcast to a webhook. Default OFF —
    # a member opts in on the settings page and links their Discord account first.
    DISCORD_DM = "discord_dm"


class EmailDelivery(str, Enum):
    """When an event's per-person email goes out (#894).

    * ``INSTANT`` — sent the moment the event is emitted, as every email always was.
    * ``DIGEST`` — buffered, then sent in the 8 AM Pacific staff digest, which drops a
      request someone decided in the meantime. For requests that ask a staff member to
      act. An ``email_to`` send (an explicit address, such as the instructor explainer
      riding ``class_review_requested``) is always instant.
    """

    INSTANT = "instant"
    DIGEST = "digest"


class ChannelDefault(str, Enum):
    """The default state of a channel for an event, before any user preference.

    * ``ON`` — opted in by default; a user may opt out.
    * ``OFF`` — opted out by default; a user may opt in.
    * ``FORCED`` — always delivered; the user cannot opt out (essentials and
      operational mail per Decision 1: receipts, security, booking/orientation
      updates, class reminders).
    """

    ON = "on"
    OFF = "off"
    FORCED = "forced"


class Recipients(str, Enum):
    """Named references to the role × scope recipient resolvers (§3).

    The :class:`EventType` stores the *reference*; :mod:`core.events.resolvers`
    owns the callables. Keeping the reference as data (not a direct callable)
    avoids an import cycle (resolvers import models; the registry is imported very
    early) and keeps event definitions declarative.
    """

    FOG_ADMINS = "fog_admins"
    GUILD_LEADERSHIP = "guild_leadership"
    GUILD_LEADERSHIP_OR_ADMINS = "guild_leadership_or_admins"
    # Capability-scoped audiences (§ admin capabilities): the holders of a capability ONLY
    # (a plain admin who doesn't hold it gets nothing until granted — see
    # ``core.events.resolvers._capability_recipients``).
    CLASS_APPROVERS = "class_approvers"
    GUILD_LEADERSHIP_OR_CLASS_APPROVERS = "guild_leadership_or_class_approvers"
    SPACE_APPROVERS = "space_approvers"
    DISCOUNT_APPROVERS = "discount_approvers"
    EVENTS_APPROVERS = "events_approvers"
    GUILD_LEADERSHIP_OR_EVENTS_APPROVERS = "guild_leadership_or_events_approvers"
    BILLING_APPROVERS = "billing_approvers"
    WEBMASTERS = "webmasters"
    # Composed union: fog admins OR REFUNDS capability holders — everyone who may issue
    # a refund (exactly the set ``refund_authority_required`` admits).
    REFUND_AUTHORITY = "refund_authority"
    GUILD_LEAD = "guild_lead"
    # The lead plus every Active Co-Lead: who hears an orientation was confirmed (#1134).
    GUILD_LEAD_AND_CO_LEADS = "guild_lead_and_co_leads"
    # The class's guild lead, or the CMS Administrators for a class with no lead (#1186).
    GUILD_LEAD_OR_CLASS_APPROVERS = "guild_lead_or_class_approvers"
    GUILD_MEMBERS = "guild_members"
    GUILD_ORIENTERS = "guild_orienters"
    # Composed (never a union): equipment in context -> the equipment's managers;
    # else the guild's orientors (personal-slot narrowing preserved).
    GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS = "guild_orienters_or_equipment_managers"
    ORIENTATION_RUNNER = "orientation_runner"
    REGISTRANT = "registrant"
    INSTRUCTOR = "instructor"
    CLASS_ROSTER = "class_roster"
    NEXT_WAITLISTED = "next_waitlisted"
    TAB_MEMBER = "tab_member"
    INVITEE = "invitee"
    LEASE_TENANT = "lease_tenant"
    ALL_ACTIVE_MEMBERS = "all_active_members"
    ALL_GUILD_LEADS = "all_guild_leads"
    EVENT_AUDIENCE = "event_audience"
    ALL_VOTERS = "all_voters"
    EVERYONE_WITH_LOGIN = "everyone_with_login"
    RELEASE_AUDIENCE = "release_audience"
    SINGLE_USER = "single_user"
    # Equipment managers: per-equipment staff rows plus the owning guild's leadership,
    # deduped; the EQUIPMENT capability holders only when that is empty (#746).
    EQUIPMENT_MANAGERS = "equipment_managers"
    # Member wiki (spec D). Composed, never a union: a reported page routes to its own
    # guild's leadership, and only a space-wide page (or a guild with nobody on it) falls
    # through to the admins.
    WIKI_SCOPE_LEADERSHIP = "wiki_scope_leadership"
    # Everyone who has authored a revision of the verified page, minus the verifier.
    WIKI_PAGE_CONTRIBUTORS = "wiki_page_contributors"
    # The kiln guild's lead and staff (#691), found by settings.KILN_GUILD_SLUG. Its own
    # audience so the settings page shows its rows to the kiln crew only, not to every
    # guild's leadership.
    KILN_CREW = "kiln_crew"
    # Facility tours (#948): the tour's guide, or the admins when it has none (#949).
    TOUR_GUIDES = "tour_guides"


@dataclass(frozen=True)
class ChannelSpec:
    """One channel and its default state for an event."""

    channel: Channel
    default: ChannelDefault

    @property
    def is_forced(self) -> bool:
        return self.default is ChannelDefault.FORCED


@dataclass(frozen=True)
class EventType:
    """One notifiable event — the unit the spine fans out.

    Args:
        key: Stable identifier; shared with the legacy trigger key, the activity
            label, and the preference key (one vocabulary).
        label: Human-facing title for settings / admin catalogue.
        description: One-line explanation for the same surfaces.
        category: Grouping for the settings + admin catalogue.
        recipient: Named resolver reference (§3); the resolver maps the event's
            ``context`` to ``[(User, reason)]``.
        channels: The channels this event fans out to, each with a default state.
        activity_kind: The :class:`core.models.SiteActivity` kind written when the
            event is emitted, or ``None`` if the event logs no activity row.
        email_shell: Which branded shell wraps this event's email HTML — ``"dark"``
            (the transactional navy card) or ``"light"`` (the hybrid release-style
            shell: logo hero band over a white body). Presentation only; the copy
            fragment stays admin-editable either way.
        email_delivery: :class:`EmailDelivery` — instant (the default) or the 8 AM
            staff digest. A digest event needs a still-open check registered in
            :mod:`core.events.resolvers`.
    """

    key: str
    label: str
    description: str
    category: str
    recipient: Recipients
    channels: tuple[ChannelSpec, ...] = field(default_factory=tuple)
    activity_kind: str | None = None
    email_shell: str = "light"
    email_delivery: EmailDelivery = EmailDelivery.INSTANT

    def channel(self, channel: Channel) -> ChannelSpec | None:
        """Return this event's spec for ``channel``, or ``None`` if not declared."""
        for spec in self.channels:
            if spec.channel is channel:
                return spec
        return None

    def has_channel(self, channel: Channel) -> bool:
        return self.channel(channel) is not None

    @property
    def channel_list(self) -> list[Channel]:
        return [spec.channel for spec in self.channels]


# --- Channel-spec shorthands -------------------------------------------------

_IN_APP_ON = ChannelSpec(Channel.IN_APP, ChannelDefault.ON)
_EMAIL_ON = ChannelSpec(Channel.EMAIL, ChannelDefault.ON)
_EMAIL_OFF = ChannelSpec(Channel.EMAIL, ChannelDefault.OFF)
_EMAIL_FORCED = ChannelSpec(Channel.EMAIL, ChannelDefault.FORCED)
_PUSH_OFF = ChannelSpec(Channel.PUSH, ChannelDefault.OFF)
_PUSH_ON = ChannelSpec(Channel.PUSH, ChannelDefault.ON)

# Events that default Push ON — the "relatively important" ones worth a phone buzz:
# time-sensitive, actionable, or directly affecting the member. Every OTHER in-app event
# still OFFERS Push (a toggle on the settings matrix) but defaults OFF, so routine /
# workflow / FYI notices (orientation completed, approval
# queues, chatty guild updates) never buzz a phone unless the member opts in.
_PUSH_ON_BY_DEFAULT: frozenset[str] = frozenset(
    {
        # Classes — your booking is affected, or a seat just opened
        "class_cancelled",
        "refund_issued",
        "class_reminder",
        "waitlist_spot_available",
        # Billing — money moved or is about to
        "tab_charged",
        "tab_charge_failed",
        "tab_approaching_limit",
        "tab_entry_added",
        # Spaces — your lease / space request outcome
        "lease_expiring",
        "space.request_approved",
        "space.request_declined",
        # Announcements you're meant to see
        "site_announcement",
        "guild_announcement",
        "class_announcement",
        # Events — reminders, plus the outcome of an event you proposed
        "event.reminder",
        "event.happening_now",
        "event.approved",
        "event.declined",
        "event.changes_requested",
        # Voting — act before it closes / results are in
        "voting.closing_soon",
        "voting.vote_soon",
        "voting.results_published",
        # Teaching — your class's review outcome (instructor).
        "instructor_class_approved",
        "instructor_changes_requested",
        # Equipment — your reservation is set (time-sensitive, carries the invite)
        "equipment.reservation_confirmed",
        # ...or a manager declined your request, so you need another time (#748)
        "equipment.reservation_declined",
        # Webmaster — an automation broke; at most one a day per automation
        "automation.failed",
        # Kiln tickets — the crew asked about your piece, usually before it goes in (#691)
        "kiln.crew_replied",
        # ...and your piece came out of the kiln, or went back to the queue with a note (#691)
        "kiln.ready_for_pickup",
        # ...or the crew deleted your ticket (a broken piece) and said why (#1025)
        "kiln.ticket_deleted",
        # Facility tours: a visitor booked a tour you give (#948)
        "tour.booked",
        # ...and your visitor is at the front desk now (#950)
        "tour.checked_in",
        # ...or another guide offered you a tour, or asked to take yours (#1308)
        "tour.trade",
        # Sell Your Work: a Shopper bought one of your pieces (#1484)
        "sell.piece_sold",
        # Someone you toured or referred joined Past Lives: you earned $50 (#1311)
        "billing.tour_credit_earned",
    }
)


def _with_push(event: EventType) -> EventType:
    """Offer Push on every in-app event, defaulting ON only for the important ones.

    Native push mirrors the in-app bell: any event that writes a bell row also offers a
    Push channel on the settings matrix. It defaults ON for the curated
    :data:`_PUSH_ON_BY_DEFAULT` set (time-sensitive / actionable / member-affecting) and
    OFF for everything else — routine, workflow, and FYI notices don't buzz a phone unless
    the member opts in. Events with no in-app bell (forced-email / broadcast-only) get no
    Push toggle. An existing Push spec is replaced in place so channel order is preserved.
    """
    if event.channel(Channel.IN_APP) is None:
        return event
    default = _PUSH_ON if event.key in _PUSH_ON_BY_DEFAULT else _PUSH_OFF
    if event.channel(Channel.PUSH) is not None:
        channels = tuple(default if spec.channel is Channel.PUSH else spec for spec in event.channels)
    else:
        channels = (*event.channels, default)
    return replace(event, channels=channels)


_DISCORD_DM_OFF = ChannelSpec(Channel.DISCORD_DM, ChannelDefault.OFF)
# Default-ON DM — reserved for per-person verdicts the member explicitly asked for (their
# event proposal's outcome): a Discord-originated proposer must hear back without hunting
# for an opt-in. The adapter no-ops for unlinked members; anyone can opt out in settings.
_DISCORD_DM_ON = ChannelSpec(Channel.DISCORD_DM, ChannelDefault.ON)


def _channels_from_trigger(trigger: triggers.Trigger) -> tuple[ChannelSpec, ...]:
    """Translate a legacy :class:`core.triggers.Trigger`'s flags into channel specs.

    Mirrors today's ``dispatch()`` semantics exactly so the seeded registry is a
    faithful structural copy:

    * In-app is always present and on (``dispatch`` always writes a bell row).
    * Email is omitted entirely for ``no_email`` triggers (in-app / push / Discord
      DM only), ``FORCED`` for ``force_email`` triggers, else default from
      ``email_default`` (on/off).
    * Push default from ``push_default`` (on/off).
    * Discord DM is always offered, default OFF — every member may opt into a
      personal DM for any of these events once they've linked their Discord account.
    """
    specs: list[ChannelSpec] = [_IN_APP_ON]
    if trigger.no_email:
        pass  # this trigger sends no email at all — no EMAIL channel is declared
    elif trigger.force_email:
        specs.append(_EMAIL_FORCED)
    else:
        specs.append(_EMAIL_ON if trigger.email_default else _EMAIL_OFF)
    specs.append(ChannelSpec(Channel.PUSH, ChannelDefault.ON if trigger.push_default else ChannelDefault.OFF))
    specs.append(_DISCORD_DM_OFF)
    return tuple(specs)


# Map each legacy trigger key to the resolver that best matches how it is sent
# today (audit-D §2). Triggers not listed fall back to ALL_ACTIVE_MEMBERS (the
# default broadcast audience, matching ``notifications.active_member_users``).
# These are the Phase-1 seed wiring; the migration phase refines per-site.
_TRIGGER_RESOLVERS: dict[str, Recipients] = {
    # Classes — member-side
    "class_reminder": Recipients.REGISTRANT,
    "registration_confirmed": Recipients.REGISTRANT,
    # class_cancelled is the site-wide "a class was cancelled" broadcast that
    # ClassOffering.archive() emits with no per-member context — it resolves ALL active
    # members (matching the pre-migration ``dispatch(active_member_users())``), not a
    # single registrant.
    "class_cancelled": Recipients.ALL_ACTIVE_MEMBERS,
    "waitlist_spot_available": Recipients.NEXT_WAITLISTED,
    "waitlist_confirmed": Recipients.REGISTRANT,
    "refund_issued": Recipients.REGISTRANT,
    # Classes — instructor-side
    "instructor_class_approved": Recipients.INSTRUCTOR,
    "instructor_changes_requested": Recipients.INSTRUCTOR,
    "instructor_new_registration": Recipients.INSTRUCTOR,
    # A guild-led class routes to that guild's lead and Class Reviewers, a reviewer who
    # teaches the class included (#816, #883); a lead-less category (guild is None in
    # context) routes to the CMS Administrators (composition, not union).
    "class_review_requested": Recipients.GUILD_LEADERSHIP_OR_CLASS_APPROVERS,
    # Guild activity
    "guild_announcement": Recipients.ALL_ACTIVE_MEMBERS,
    "orientation_requested": Recipients.GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS,
    "orientation_update": Recipients.REGISTRANT,
    # guild_joined notifies the guild LEAD only today (audit-D audience J); the
    # orientation Decision-7 fan-out fix is scoped to orientation events, not this one.
    "guild_joined": Recipients.GUILD_LEAD,
    # Billing / tab
    # refund_failed is the admin-facing async-refund-failure alert — it routes to
    # the Billing Administrators (holders only), like billing.charge_failed_admin.
    "refund_failed": Recipients.BILLING_APPROVERS,
    "tab_charged": Recipients.TAB_MEMBER,
    "tab_charge_failed": Recipients.TAB_MEMBER,
    "tab_entry_added": Recipients.TAB_MEMBER,
    "tab_approaching_limit": Recipients.TAB_MEMBER,
    # Membership
    "new_member_joined": Recipients.FOG_ADMINS,
    # Spaces / leases
    "lease_expiring": Recipients.LEASE_TENANT,
    # Member wiki (spec D)
    "wiki.page_reported": Recipients.WIKI_SCOPE_LEADERSHIP,
    "wiki.page_proposed": Recipients.WIKI_SCOPE_LEADERSHIP,
    "wiki.page_verified": Recipients.WIKI_PAGE_CONTRIBUTORS,
    # Admin broadcasts
    "site_announcement": Recipients.ALL_ACTIVE_MEMBERS,
}

# Map each legacy trigger key to its SiteActivity kind where one exists today
# (audit-E). Triggers with no corresponding activity kind get ``None`` (no
# activity row is written when they are emitted).
_TRIGGER_ACTIVITY_KINDS: dict[str, str | None] = {
    "class_reminder": None,
    # ``registration_confirmed`` / ``waitlist_confirmed`` / ``class_review_requested`` /
    # ``instructor_class_approved`` log NO SiteActivity via emit: the classes app writes its
    # own ``CmsActivity`` row at each of these workflow points, and ``classes.activity.log``
    # already MIRRORS that CmsActivity into the matching SiteActivity kind
    # (registration_created→class_registered, waitlist_joined→class_waitlist_joined,
    # class_submitted, class_approved — see ``classes/activity._SITE_KIND_MAP``). If emit
    # also logged the SiteActivity here it would write the row twice. Keeping these ``None``
    # makes the CmsActivity mirror the single source of the SiteActivity, exactly as today.
    "registration_confirmed": None,
    # ``class_cancelled`` / ``refund_issued`` log NO SiteActivity via emit: the classes app
    # already writes the CmsActivity at each workflow point and ``classes.activity.log``
    # MIRRORS it into the matching SiteActivity kind (class_archived→class_cancelled,
    # registration_refunded→refund_issued — see ``classes.activity._SITE_KIND_MAP``). If
    # emit also logged the SiteActivity here it would write the row twice; keeping these
    # ``None`` makes the CmsActivity mirror the single source, exactly as before the
    # dispatch→emit migration.
    "class_cancelled": None,
    "waitlist_spot_available": None,
    "waitlist_confirmed": None,
    "refund_issued": None,
    # refund_failed logs no SiteActivity: the refund service writes the CmsActivity
    # (REGISTRATION_REFUND_FAILED) itself, deliberately unmirrored to the site feed.
    "refund_failed": None,
    "instructor_class_approved": None,
    "instructor_changes_requested": None,
    "instructor_new_registration": None,
    "class_review_requested": None,
    "guild_announcement": "guild_announcement",
    "orientation_requested": "orientation_requested",
    "orientation_update": None,
    "guild_joined": "guild_joined",
    "tab_charged": "tab_charged",
    "tab_charge_failed": "tab_charge_failed",
    # ``tab_entry_added`` logs NO SiteActivity via emit: ``Tab.add_entry`` already writes
    # the TAB_ENTRY_ADDED SiteActivity (attributed to the adding admin). Keeping this
    # ``None`` makes that the single source after the dispatch→emit migration.
    "tab_entry_added": None,
    "tab_approaching_limit": None,
    "new_member_joined": "member_signup",
    "lease_expiring": None,
    # Both wiki events log NO SiteActivity via emit. emit() writes its activity row with
    # actor and target only and no payload, and the payload is the useful half here (the
    # reason, the reporter, the verifier's role) — so the model methods write those rows
    # themselves, exactly as tab_entry_added does, and one row has one source.
    "wiki.page_reported": None,
    "wiki.page_proposed": None,
    "wiki.page_verified": None,
    "site_announcement": "site_announcement",
}


def _seed_from_triggers() -> list[EventType]:
    """Build the event catalogue from the legacy trigger catalogue.

    Every legacy trigger becomes one :class:`EventType` with the same key, label,
    description, and category, its resolver from ``_TRIGGER_RESOLVERS`` (defaulting
    to ALL_ACTIVE_MEMBERS), its channels translated from the trigger's flags, and
    its activity kind from ``_TRIGGER_ACTIVITY_KINDS``. This guarantees the new
    registry is a faithful, exhaustive copy of the existing catalogue.
    """
    events: list[EventType] = []
    for trigger in triggers.TRIGGERS:
        events.append(
            EventType(
                key=trigger.key,
                label=trigger.label,
                description=trigger.description,
                category=trigger.category,
                recipient=_TRIGGER_RESOLVERS.get(trigger.key, Recipients.ALL_ACTIVE_MEMBERS),
                channels=_channels_from_trigger(trigger),
                activity_kind=_TRIGGER_ACTIVITY_KINDS.get(trigger.key),
            )
        )
    return events


# --- Phase 6: net-new user-facing events on the spine (design §4, Decisions 4-5) -
#
# These events are NOT seeded from the legacy trigger catalogue — they are real new
# broadcasts/emails the redesign adds. Two of them (``guild_announcement`` /
# ``site_announcement``) re-use the existing seeded keys (already curated in
# ``copy.py``) but REPLACE the Phase-1 seed entry so they carry the correct
# role×scope resolver and the Discord broadcast channel. The other four are entirely
# new keys (dotted, matching the design's vocabulary).
#
# Channel-spec shorthands for the new events:
_DISCORD_ON = ChannelSpec(Channel.DISCORD, ChannelDefault.ON)

# New event keys (single vocabulary — these strings ARE the preference / audit keys).
MEMBER_INVITED = "member.invited"
MEMBER_LOGIN_INVITE = "member.login_invite"
GUILD_ANNOUNCEMENT = "guild_announcement"  # re-uses the seeded key + curated copy
SITE_ANNOUNCEMENT = "site_announcement"  # re-uses the seeded key + curated copy
CLASS_ANNOUNCEMENT = "class_announcement"  # an instructor posts to their class's confirmed roster
VOTING_CLOSING_SOON = "voting.closing_soon"
VOTING_VOTE_SOON = "voting.vote_soon"
VOTING_OFFICERS_CLOSING_SOON = "voting.officers_closing_soon"
VOTING_RESULTS_PUBLISHED = "voting.results_published"
VOTING_RESULTS_READY = "voting.results_ready"
VOTING_DISCORD_REMINDER = "voting.discord_reminder"
VOTING_RESULTS_DISCORD = "voting.results_discord"
RELEASE_PUBLISHED = "release.published"
EVENT_GUILD_PUBLISHED = "event.guild_published"
# Was "event.community_published" until #512 part 6, which copied members' saved rows across.
EVENT_EVENT_PUBLISHED = "event.event_published"
EVENT_LEAD_MEETING_PUBLISHED = "event.lead_meeting_published"
# Instructor-raised staff notices on a live class (class-lifecycle spec PR 2).
CLASS_CANCELLED_ADMIN_NOTICE = "class_cancelled_admin_notice"
# An instructor moved the dates of their own live class (#1186).
CLASS_RESCHEDULED = "class_rescheduled"
CLASS_RESCHEDULED_LEAD_NOTICE = "class_rescheduled_lead_notice"
WIKI_GUILD_DIGEST_MONTHLY = "wiki.guild_digest_monthly"
# The Monthly Update (#1778): the email an admin sends members about last month's portal changes,
# and the reminder on the 1st that it is ready to send.
MONTHLY_UPDATE = "member_portal.monthly_update"
MONTHLY_UPDATE_READY = "member_portal.monthly_update_ready"
EVENT_SUBMITTED = "event.submitted"
EVENT_APPROVED = "event.approved"
EVENT_CHANGES_REQUESTED = "event.changes_requested"
EVENT_DECLINED = "event.declined"
EVENT_REMINDER = "event.reminder"
EVENT_HAPPENING_NOW = "event.happening_now"
SPACE_LEASE_REQUESTED = "space.lease_requested"
SPACE_CUBBY_REQUESTED = "space.cubby_requested"
SPACE_REQUEST_APPROVED = "space.request_approved"
SPACE_REQUEST_DECLINED = "space.request_declined"
DISCORD_GUILDS_IMPORTED = "discord_guilds_imported"
ORIENTATION_COMPLETED = "orientation.completed"  # dotted, matches the new-event vocabulary
DISCOUNT_CODE_INSTRUCTOR_MADE = "discount_code.instructor_made"  # an instructor made a live code (#1184)
BILLING_CHARGE_FAILED_ADMIN = "billing.charge_failed_admin"  # a member's tab charge failed (Billing Admins)
WAITLIST_PROMOTED = "waitlist_promoted"  # staff hand-picked a waitlister into the class (plain "you're in")
WAITLIST_PROMOTED_PAY = "waitlist_promoted_pay"  # promoted with a balance due — "you're in" + pay link
REGISTRATION_REMOVED = "registration_removed"  # staff removed a registrant (seat-holder or waitlister)
REGISTRATION_MOVED = "registration_moved"  # staff reassigned a registrant to a different class
GUILD_WELCOME = "guild_welcome"  # transactional per-guild join welcome — email only via email_to, no matrix row
EQUIPMENT_RESERVATION_CONFIRMED = "equipment.reservation_confirmed"  # your reservation is set (+ .ics)
EQUIPMENT_RESERVATION_CANCELLED_BY_MANAGER = "equipment.reservation_cancelled_by_manager"  # with the reason
EQUIPMENT_RESERVATION_MADE = "equipment.reservation_made"  # awareness ping to the equipment's managers
EQUIPMENT_RESERVATION_CANCELLED = "equipment.reservation_cancelled"  # the member's own cancel, with any late fee
EQUIPMENT_RESERVATION_REQUESTED = "equipment.reservation_requested"  # your request is in, the time held (#748)
EQUIPMENT_RESERVATION_NEEDS_APPROVAL = "equipment.reservation_needs_approval"  # managers: approve or decline (#748)
EQUIPMENT_RESERVATION_DECLINED = "equipment.reservation_declined"  # a manager declined your request, with why (#748)
EQUIPMENT_RESERVATION_MESSAGE_TO_MEMBER = (
    "equipment.reservation_message_to_member"  # a manager wrote on your reservation
)
EQUIPMENT_RESERVATION_MESSAGE_TO_MANAGERS = (
    "equipment.reservation_message_to_managers"  # a member wrote on their reservation
)
EQUIPMENT_CREDIT_GRANTED = "equipment.credit_granted"  # a manager gave you hourly credit on an item (#787)
BILLING_LATE_FEE_PAID = "billing.late_fee_paid"  # the receipt for a paid late cancellation fee
BILLING_LATE_FEE_WAIVED = "billing.late_fee_waived"  # an unpaid late cancellation fee was forgiven
BILLING_GIFT_CERTIFICATE = "billing.gift_certificate"  # someone bought you a gift certificate: the code (#1490)
BILLING_GIFT_CERTIFICATE_RECEIPT = "billing.gift_certificate_receipt"  # the buyer's receipt for one (#1490)
BILLING_ORIENTATION_BILL = "billing.orientation_bill"  # an orientor billed you for an orientation you took (#1111)
BILLING_ORIENTATION_BILL_REMINDER = "billing.orientation_bill_reminder"  # your orientation bill is still unpaid (#1120)
BILLING_ORIENTATION_BILL_UNPAID = "billing.orientation_bill_unpaid"  # a bill you sent is unpaid at 30 days (#1120)
BILLING_FINE_NOTICE = "billing.fine_notice"  # you were fined: what happened, the amount and the 48 hours (#1676)
BILLING_FINE_NEEDS_APPROVAL = "billing.fine_needs_approval"  # a fine waits for an admin before its notice (#1676)
BILLING_FINE_CONTESTED = "billing.fine_contested"  # a member contested a fine you decide (#1676)
BILLING_FINE_CANCELLED = "billing.fine_cancelled"  # a fine you were sent was taken back: you owe nothing (#1676)
BILLING_FINE_DECIDED = "billing.fine_decided"  # the fine you contested was upheld, reduced or voided (#1676)
BILLING_FINE_INVOICE = "billing.fine_invoice"  # the invoice for a fine that stands, with its Pay button (#1676)
BILLING_FINE_PAID = "billing.fine_paid"  # the receipt for a fine you paid (#1676)
BILLING_FINE_CHANGED = "billing.fine_changed"  # your fine was reduced or voided after its 48 hours (#1676)
BILLING_FINE_WORK_APPROVED = "billing.fine_work_approved"  # you may work your fine off: it is on hold (#1676)
BILLING_FINE_WORK_MARKED = (
    "billing.fine_work_marked"  # the work on your fine was marked done, or not good enough (#1676)
)
BILLING_FINE_WORK_OVERDUE = "billing.fine_work_overdue"  # work you approved on a fine is past its due date (#1676)
BILLING_FINE_UNPAID = "billing.fine_unpaid"  # a fine is still unpaid 30 days after its invoice (#1676)
BILLING_FINE_REFUNDED = "billing.fine_refunded"  # money you paid for a fine went back to your card (#1676)
BILLING_PAYOUT_FAILED_ADMIN = "billing.payout_failed_admin"  # Stripe rejected a payout transfer (#662)
BILLING_PAYOUTS_INVITE = "billing.payouts_invite"  # a payee's first owed share: set up payouts (#662)
BILLING_PAYOUT_REVERSAL_FAILED_ADMIN = "billing.payout_reversal_failed_admin"  # a share take back failed (#662)
BILLING_TOUR_CREDIT_EARNED = "billing.tour_credit_earned"  # someone you toured or referred joined: $50 (#1311)
BILLING_TOUR_CREDIT_OWED_ADMIN = "billing.tour_credit_owed_admin"  # a $50 credit awaits a choice (#1311, #1896)
# Staff and admin emails that used to go out to a fixed address list (#524). The four
# payment alerts keep their old trigger_kind strings as keys, so the email log reads as one series.
CLASS_REGISTRATION_ADMIN_NOTICE = "class_registration_admin_notice"  # the Admins' copy of a new registration
CLASSES_DUPLICATE_PAYMENT_ALERT = "classes.duplicate_payment_alert"  # a settled balance was paid again
CLASSES_ORPHANED_PAYMENT_ALERT = "classes.orphaned_payment_alert"  # paid on a registration that lost its seat
CLASSES_BILLING_REVIEW_ALERT = "classes.billing_review_alert"  # class money the app could not settle on its own
CLASSES_EVENTBRITE_FINISH_REGISTRATION = "classes.eventbrite_finish_registration"  # an Eventbrite buyer's finish link
CLASSES_ORDER_RECEIPT = "classes.order_receipt"  # the buyer's one receipt for seats others take (#1671)
CLASSES_GIFTED_SEAT = "classes.gifted_seat"  # a free seat an instructor or admin gave you, to finish (#1703)
BILLING_LATE_FEE_ORPHAN_PAYMENT = "billing.late_fee_orphan_payment"  # a paid fee Checkout with no fee to mark
MEMBERSHIP_ORIENTATION_ORPHAN_PAYMENT = "membership.orientation_orphan_payment"  # a paid Checkout, no booking
BILLING_GIFT_CERTIFICATE_REVERSED = "billing.gift_certificate_reversed"  # a certificate's payment went back: frozen
SELL_GIFT_CODE_SHORT = "sell.gift_code_short"  # a piece's card was charged but its gift code held less
AUTOMATION_FAILED = "automation.failed"  # a scheduled job failed (Webmasters, once a day per job)
FEEDBACK_REQUEST_LIVE = "feedback.request_live"  # a release listing your request shipped (#693 part 2)
FEEDBACK_REQUEST_UPDATED = "feedback.request_updated"  # your feature request or bug report moved, or got a note (#693)
FEEDBACK_COMMENT_ADDED = "feedback.comment_added"  # Past Lives wrote on a request you sent
FEEDBACK_MEMBER_REPLIED = (
    "feedback.member_replied"  # a sender wrote back on their request (the Webmasters and the assignee)
)
FEEDBACK_REQUEST_ASSIGNED = "feedback.request_assigned"  # an admin handed you a feedback request (#1678)
ORIENTATION_MESSAGE_TO_MEMBER = "orientation.message_to_member"  # an orientor wrote on your orientation booking
ORIENTATION_MESSAGE_TO_ORIENTORS = "orientation.message_to_orientors"  # a member wrote on their orientation booking
ORIENTATION_CONFIRMED_TO_LEAD = "orientation.confirmed_to_lead"  # someone else confirmed one in your guild (#1127)
ORIENTATION_WAITING_TO_LEAD = "orientation.waiting_to_lead"  # a request in your guild waits on an Orientor (#1299)
CLASS_MESSAGE_TO_INSTRUCTORS = "class.message_to_instructors"  # a reviewer wrote on your class (#975)
CLASS_UNDER_MINIMUM = "class.under_minimum"  # a day before registration closes, still short (#1182)
CLASS_MESSAGE_TO_REVIEWERS = "class.message_to_reviewers"  # an instructor wrote on a class you review (#975)
KILN_CREW_REPLIED = "kiln.crew_replied"  # the kiln crew wrote on your kiln ticket (#691)
KILN_MAKER_REPLIED = "kiln.maker_replied"  # a maker wrote on a kiln ticket (the kiln crew, #691)
KILN_READY_FOR_PICKUP = "kiln.ready_for_pickup"  # your pieces came out of a firing (#691 part 3)
KILN_TICKET_DELETED = "kiln.ticket_deleted"  # the crew or a site admin deleted your kiln ticket (#1025)
KILN_USE_REPORT_MONTHLY = "kiln.use_report_monthly"  # the kiln crew's monthly Kiln Use Overview (#1228)
TOUR_BOOKED = "tour.booked"  # a visitor booked one of your facility tours (#948)
TOUR_VISITOR_CHANGED = "tour.visitor_changed"  # a visitor moved or cancelled your tour from their email (#948)
TOUR_VISITOR_UPDATE = "tour.visitor_update"  # the visitor's own tour emails, by address only (#948)
TOUR_CHECKED_IN = "tour.checked_in"  # your visitor checked in at the front desk kiosk (#950)
TOUR_TRADE = "tour.trade"  # a guide offered you a tour, asked to take yours, or answered your trade (#1308)
TOUR_NOTE_ADDED = "tour.note_added"  # someone wrote a note on one of your tours, or one you wrote on (#1274)
CUBBIES_RENTED = "cubbies.rented"  # your cubby rental is active (#978)
CUBBIES_PAYMENT_FAILED = "cubbies.payment_failed"  # a monthly cubby charge failed, once per invoice (#978)
CUBBIES_RENTAL_ENDED = "cubbies.rental_ended"  # your cubby rental ended and the cubby is free (#978)
CUBBIES_RENTAL_REFUNDED = "cubbies.rental_refunded"  # someone got the cubby first; your payment came back (#978)
CUBBIES_RENTAL_STARTED = "cubbies.rental_started"  # staff: a member rented one of the guild's cubbies (#979)
CUBBIES_RENTAL_PAST_DUE = "cubbies.rental_past_due"  # staff: a cubby rental's monthly charge failed (#979)
CUBBIES_STAFF_RENTAL_ENDED = "cubbies.staff_rental_ended"  # staff: a cubby rental ended; clear the shelf (#979)
CUBBIES_RENTAL_UNFOLLOWABLE = "cubbies.rental_unfollowable"  # staff: a cubby subscription changed on Stripe beyond what the rental mirrors (#1577)
CUBBIES_WAITLIST_OPENED = "cubbies.waitlist_opened"  # a cubby opened in a guild whose waitlist you're first on (#980)
TOUR_CALENDAR_BUSY = "tour.calendar_busy"  # your Google Calendar now shows you busy during a booked tour (#951)
TOUR_CALENDAR_BROKEN = "tour.calendar_broken"  # Google stopped accepting your calendar connection (#951)
TOUR_CALENDAR_GONE = "tour.calendar_gone"  # the calendar you picked for tours is gone; the main one took over (#951)
TOUR_CALENDAR_UNREAD = "tour.calendar_unread"  # your Google Calendar could not be read for over an hour (#951)
GUILD_NEEDS_ATTENTION = "guild.needs_attention"  # a guild breaks a Needs attention rule (#953)
GUILD_STAFF_WELCOME = "guild_staff.welcome"  # you were made a guild lead or staff: your tools and the rules (#1076)
GUILD_INVITED = "guild.invited"  # a guild's lead, staff or an admin invited you to join it (#1137)
MEMBERSHIP_DISCORD_RECONNECT = "membership.discord_reconnect"  # linked but off the server: reconnect (#1239)
PERMISSION_GRANTED = "permission.granted"  # an admin turned on a permission for you: what it does and where (#1163)
POLLS_EMAIL_POLL_LIVE = "polls.email_poll_live"  # a poll from Email Members went live, with your link (#1142)
POLLS_EMAIL_POLL_REMINDER = "polls.email_poll_reminder"  # a poll you have not answered closes soon (#1142)
COUNCIL_NOTES_POSTED = "council.notes_posted"  # an officer posted Council Meeting notes on Home (#1359)
GUILD_MAILING_LIST_UNSUBSCRIBED = "guild.mailing_list_unsubscribed"  # a guest left a guild mailing list (#1763)
COUNCIL_MEETING_REMINDER = "council.meeting_reminder"  # a Council Reminders email before a meeting (#1737)
SELL_PIECE_SOLD = "sell.piece_sold"  # a Shopper bought a piece you sell: the price and your estimated share (#1484)
SELL_PIECE_SOLD_ADMIN = "sell.piece_sold_admin"  # Billing Administrators: a piece sold (#1484)
SELL_PIECE_RECEIPT = "sell.piece_receipt"  # the Shopper's receipt for a piece they bought (#1584)

# event.reminder keeps Discord OFF (the bell is enough; per-offset channel posts would
# clutter the guild channel) but declares it so a lead can flip it on later; happening-now
# posts a one-shot "starting now" to the guild channel.
_DISCORD_OFF = ChannelSpec(Channel.DISCORD, ChannelDefault.OFF)


_NEW_EVENTS: list[EventType] = [
    # 1. member.invited — the invitee MUST receive it (forced email). In-app would
    #    have nowhere to land (the invitee has no account yet), so email only.
    EventType(
        key=MEMBER_INVITED,
        label="You're invited to Past Lives",
        description="A makerspace invitation was sent to a prospective member.",
        category="Membership",
        recipient=Recipients.INVITEE,
        channels=(_EMAIL_FORCED,),
        # No activity row from emit: ``Invite.create_and_send`` already logs the
        # MEMBER_INVITED SiteActivity with the inviting admin as the actor (the
        # email-sending path doesn't know who that is). Keeping this ``None`` makes
        # that the single, correctly-attributed source of the activity row.
        activity_kind=None,
    ),
    # 1b. member.login_invite — an existing, not-signed-in member is emailed a
    #    first-time sign-in link (distinct from member.invited, which rejects existing
    #    members). The member already has an account (provisioned), but the whole point
    #    is to reach someone who hasn't logged in — an in-app bell they'll never check
    #    is noise — so this is a forced email only, addressed to the single member.
    EventType(
        key=MEMBER_LOGIN_INVITE,
        label="Sign in to Past Lives for the first time",
        description="An existing member who hasn't signed in yet was emailed a sign-in link.",
        category="Membership",
        recipient=Recipients.SINGLE_USER,
        channels=(_EMAIL_FORCED,),
        # No activity row from emit — the hub view that triggers this stamps its own
        # audit/activity (Phase 2); keeping this None avoids a duplicate.
        activity_kind=None,
    ),
    # 2. guild.announcement — a guild lead/staff posts; the guild's members hear it.
    #    In-app on, email opt-out, Discord broadcast on. REPLACES the Phase-1 seed
    #    entry (which routed to ALL_ACTIVE_MEMBERS with no Discord).
    EventType(
        key=GUILD_ANNOUNCEMENT,
        label="Guild announcement",
        description="A guild you follow posted an announcement. Pick which guilds in your hub Settings.",
        category="Guilds",
        recipient=Recipients.GUILD_MEMBERS,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind="guild_announcement",
    ),
    # 3. site.announcement — an admin broadcasts site-wide to all active members.
    #    In-app on, email opt-out, Discord broadcast on. REPLACES the Phase-1 seed
    #    entry (adds the Discord channel).
    EventType(
        key=SITE_ANNOUNCEMENT,
        label="Makerspace-wide announcement",
        description="Staff posted a site-wide notice.",
        category="Announcements",
        recipient=Recipients.ALL_ACTIVE_MEMBERS,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind="site_announcement",
    ),
    # 3b. class.announcement — an instructor posts to their class's confirmed roster.
    #     In-app on, email opt-out, push on by default (via _with_push). No Discord
    #     broadcast and no activity row: a class announcement is a direct notice to
    #     enrolled students, not a public site-wide post.
    EventType(
        key=CLASS_ANNOUNCEMENT,
        label="Class announcement",
        description="An instructor of a class you're in posted an update.",
        category="Classes",
        recipient=Recipients.CLASS_ROSTER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # 4. voting.closing_soon — scheduled N days (VotingSettings.reminder_lead_days)
    #    before the month-end close, to each member who has voted, carrying their own
    #    recorded 1st/2nd/3rd. Per-member (REGISTRANT), so email + in-app only — a
    #    personalized per-member email is not a broadcast (no Discord).
    EventType(
        key=VOTING_CLOSING_SOON,
        label="Polls closing soon",
        description="A few days before the monthly funding vote closes, to members who've voted.",
        category="Voting",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
        email_shell="light",
    ),
    # 4b. voting.vote_soon — the nudge to members who've signed in but never voted.
    #    Per-member (REGISTRANT), email + in-app.
    EventType(
        key=VOTING_VOTE_SOON,
        label="Vote soon",
        description="A reminder to members who've signed in but haven't cast a funding vote yet.",
        category="Voting",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
        email_shell="light",
    ),
    # 4c. voting.officers_closing_soon — the heads-up to guild leadership (leads and guild
    #    staff) fired at the same lead as the member reminders,
    #    carrying turnout so leadership can rally their guilds before close. One shared
    #    message (no per-member ballot), so a broadcast-style recipient list is correct.
    EventType(
        key=VOTING_OFFICERS_CLOSING_SOON,
        label="Officer heads-up: vote closing",
        description="A turnout heads-up to guild leadership before the monthly funding vote closes.",
        category="Voting",
        recipient=Recipients.ALL_GUILD_LEADS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
        email_shell="light",
    ),
    # 5. voting.results_published — the personalized member results email, now the headless
    #    fallback only (manage.py send_funding_results → FundingSnapshot.send_results loops
    #    raw_votes and emits once per voter). The normal path is the results announcement an
    #    admin drafts from the Voting page and sends through the composer (site_announcement).
    #    Per-member (REGISTRANT); the snapshot-taken activity is logged once in take(), so
    #    this writes no activity row.
    EventType(
        key=VOTING_RESULTS_PUBLISHED,
        label="Guild funding results published",
        description="This month's votes are counted and the allocation is published.",
        category="Voting",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # 5b. voting.results_ready — the admin-facing "results are in" ping, emitted by take(),
    #    so admins review the numbers and draft the results announcement. Email + in-app to
    #    FOG admins; logs no activity (take does).
    EventType(
        key=VOTING_RESULTS_READY,
        label="Funding results ready to send",
        description="A funding snapshot was taken — review the numbers and send results to members.",
        category="Voting",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # 6. release.published — "a new version has been released!" to everyone with a
    #    login (∪ active members ∪ admins; everyone_with_login already supersets
    #    these but the union resolver is explicit + robust). Email opt-out, in-app
    #    on, Discord broadcast on. Mirrors the GitHub-Actions Discord changelog post.
    EventType(
        key=RELEASE_PUBLISHED,
        label="A new version is out",
        description="A new version of the Past Lives app was released.",
        category="Announcements",
        recipient=Recipients.RELEASE_AUDIENCE,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind=None,
    ),
    # 7. event.guild_published — a guild lead/staffer posts their guild's meeting/event.
    #    Goes to the guild's members; in-app on, email ON by default (owner call, copy-review
    #    2026-08-18: a member who joined a guild should hear about its events by email unless
    #    they opt out), Discord on. Carries ``guild`` in context, so the routing sibling
    #    dual-routes it to the central channel AND the guild's own webhook.
    EventType(
        key=EVENT_GUILD_PUBLISHED,
        label="New guild event",
        description="A guild you follow scheduled a meeting or event.",
        category="Events",
        recipient=Recipients.GUILD_MEMBERS,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind=None,
    ),
    # 8. event.event_published — an admin posts a guild-less event (One Mic Night,
    #    Potluck). Every active member; in-app on, email ON by default (owner call,
    #    copy-review 2026-08-18), Discord on (central). The KEY and its recipients are
    #    fixed by #505; only the words a member reads changed.
    EventType(
        key=EVENT_EVENT_PUBLISHED,
        label="New event at the space",
        description="An event for the whole makerspace was scheduled.",
        category="Events",
        recipient=Recipients.ALL_ACTIVE_MEMBERS,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind=None,
    ),
    # 9. event.lead_meeting_published — an admin posts the cross-guild Guild Lead Meeting.
    #    Notifies every guild lead and staffer site-wide; in-app on, email ON by default
    #    (owner call, copy-review 2026-08-18), Discord on (central). The event still shows on
    #    the Calendar for all members.
    EventType(
        key=EVENT_LEAD_MEETING_PUBLISHED,
        label="Guild Lead Meeting scheduled",
        description="A cross-guild leadership meeting was scheduled.",
        category="Events",
        recipient=Recipients.ALL_GUILD_LEADS,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_ON),
        activity_kind=None,
    ),
    # 14. event.submitted — a member proposed a Calendar event; it lands in the
    #     review queue. Goes to the guild's leadership OR (site-wide → admins). A per-person
    #     workflow reply: in-app + email, no Discord broadcast.
    EventType(
        key=EVENT_SUBMITTED,
        label="Event proposal submitted",
        description="A member proposed a Calendar event that needs review.",
        category="Events",
        recipient=Recipients.GUILD_LEADERSHIP_OR_EVENTS_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # 15. event.approved — the proposer hears their event is live on the calendar.
    EventType(
        key=EVENT_APPROVED,
        label="Your event was approved",
        description="A reviewer approved a member's proposed event and it's now published.",
        category="Events",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_DM_ON),
        activity_kind=None,
    ),
    # 16. event.changes_requested — the proposer is asked to edit + resubmit.
    EventType(
        key=EVENT_CHANGES_REQUESTED,
        label="Changes requested on your event",
        description="A reviewer asked the proposer to adjust their event and resubmit.",
        category="Events",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_DM_ON),
        activity_kind=None,
    ),
    # 17. event.declined — the proposal was turned down.
    EventType(
        key=EVENT_DECLINED,
        label="Your event wasn't approved",
        description="A reviewer declined a member's proposed event.",
        category="Events",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON, _DISCORD_DM_ON),
        activity_kind=None,
    ),
    # 18. event.reminder — a 7/3/1-day-before nudge for an upcoming event, to the
    #     same audience the launch announcement reached (by scope, via event_audience). In-app
    #     on; email + Discord OFF (the bell is enough — Discord flippable later).
    EventType(
        key=EVENT_REMINDER,
        label="Event reminder",
        description="A reminder before an event you're invited to starts.",
        category="Events",
        recipient=Recipients.EVENT_AUDIENCE,
        channels=(_IN_APP_ON, _EMAIL_OFF, _DISCORD_OFF),
        activity_kind=None,
    ),
    # 19. event.happening_now — a single "starting now" ping to the same launch audience.
    #     In-app on, email off, Discord ON (a one-shot "starting now" in the channel is useful).
    EventType(
        key=EVENT_HAPPENING_NOW,
        label="Event starting now",
        description="A ping when an event you're invited to begins.",
        category="Events",
        recipient=Recipients.EVENT_AUDIENCE,
        channels=(_IN_APP_ON, _EMAIL_OFF, _DISCORD_ON),
        activity_kind=None,
    ),
    # 20. discord_guilds_imported — the one "we set up your N guilds" confirmation sent
    #     right after a member links Discord and their reacted/app guilds are imported.
    #     Addressed with an explicit ``email_to`` (transactional: sends regardless of
    #     broadcast preferences — the member just proved account control via Discord
    #     OAuth), so this is EMAIL-only with no in-app bell row (the resolver only governs
    #     the un-used in-app/push fan-out — keep those off). The REGISTRANT resolver reads
    #     ``context["member"]``.
    EventType(
        key=DISCORD_GUILDS_IMPORTED,
        label="Your Past Lives guilds are set up",
        description="After linking Discord, a one-time confirmation of the guilds we set you up in.",
        category="Guilds",
        recipient=Recipients.REGISTRANT,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    # 20b. guild_welcome — the per-guild join welcome email. Transactional: addressed with an
    #      explicit ``email_to`` (sends regardless of preferences — the member deliberately
    #      joined), so it declares NO channel at all. The REGISTRANT resolver reads
    #      ``context["member"]`` = None, so the unused in-app/push fan-out finds nobody, and
    #      declaring no EMAIL channel keeps it off the member settings matrix (like the
    #      orientation thank-you, which piggybacks on orientation_update). ``activity_kind``
    #      stays None — member_joined_guild's guild_joined emit already logs GUILD_JOINED.
    # The Eventbrite buyer's link to finish registering (#652). Transactional, sent only
    # through ``email_to`` to an address that may have no account, so it declares no
    # channel and stays off the settings matrix, like the guild welcome below.
    EventType(
        key=CLASSES_EVENTBRITE_FINISH_REGISTRATION,
        label="Finish registering for an Eventbrite booking",
        description="An Eventbrite buyer's link to sign the waiver and answer the class questions.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    # The buyer's one receipt for an order of seats someone else takes, gifts and group seats alike
    # (#1671; it replaced the gift a class receipt of #1490 part 6). Each attendee's own email rides
    # registration_confirmed; the receipt goes only through ``email_to`` to a buyer who may have no
    # account, so it declares no channel and stays off the settings matrix, like the gift certificate receipt.
    EventType(
        key=CLASSES_ORDER_RECEIPT,
        label="Class order receipt",
        description="The buyer's receipt for seats they paid for: who each seat is for and how it was paid.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    # A free seat given with Gift a Class (#1703): the holder's one email, with the link to add their
    # name and sign the waiver. It goes only through ``email_to``, to someone who may have no account,
    # so it declares no channel and stays off the settings matrix, like the Eventbrite finish email.
    EventType(
        key=CLASSES_GIFTED_SEAT,
        label="You've been gifted a class",
        description="A free seat an instructor or admin gave someone, with the link to add their name and sign the waiver.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    EventType(
        key=GUILD_WELCOME,
        label="Welcome to the guild",
        description="A warm welcome when a member joins one of your guilds.",
        category="Guilds",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    # 21. orientation.completed — a member finished their orientation; welcome them to the
    #     guild. Discord only (no email — a light social nudge, not an inbox item — and no
    #     bell: a welcome belongs in the room the guild talks in, not in every member's
    #     notification list). Carries ``guild`` in context, so the post DUAL-ROUTES: the
    #     central notify webhook AND the guild's own, per ``_broadcast_fan_out``. Declaring
    #     no IN_APP also drops the Push channel (``_with_push`` returns early) and the
    #     settings row (``_visible_events`` keeps only events with a per-user channel), which
    #     is the point: nothing here is a per-member preference. ``activity_kind`` stays
    #     None: ``complete_orientation`` already logs the ORIENTATION_COMPLETED
    #     SiteActivity, so emit must NOT log a duplicate.
    EventType(
        key=ORIENTATION_COMPLETED,
        label="Orientation completed — welcome",
        description="A member finished their orientation; welcome them to the guild.",
        category="Orientations",
        recipient=Recipients.GUILD_MEMBERS,
        channels=(_DISCORD_ON,),
        activity_kind=None,
    ),
    # 22-25. space.* — the interactive space map's request flow. All four are personal
    #     workflow notices (a named member asked; a named member is answered), never a
    #     broadcast, so they are in-app + email with no Discord. ``activity_kind`` is
    #     "space_request" on all four so the spine writes exactly one SiteActivity row per
    #     event — the views never log their own.
    #
    # 22. space.lease_requested — a member wants to lease a studio. Studios are org-owned,
    #     so this always routes to the makerspace admins.
    EventType(
        key=SPACE_LEASE_REQUESTED,
        label="Studio space requested",
        description="A member asked for a studio space from the space map.",
        category="Spaces & Equipment",
        recipient=Recipients.SPACE_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind="space_request",
    ),
    # 23. space.cubby_requested — a member wants a shelf. Routes to the makerspace admins,
    #     same inbox as a studio lease: the request flow was deliberately lightened so a
    #     single audience triages everything. Reversible — restore GUILD_LEADERSHIP_OR_ADMINS
    #     here (and the guild-lead branch in SpaceRequest.review_audience_label) to send a
    #     guild-owned shelf back to that guild's lead + staff.
    EventType(
        key=SPACE_CUBBY_REQUESTED,
        label="Shelf requested",
        description="A member asked for a shelf from the space map.",
        category="Spaces & Equipment",
        recipient=Recipients.SPACE_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind="space_request",
    ),
    # 24. space.request_approved — the member hears yes. Approving does not create a lease;
    #     the copy says a human will be in touch to finalize it.
    EventType(
        key=SPACE_REQUEST_APPROVED,
        label="Your space request was approved",
        description="A reviewer approved a member's studio or cubby request.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind="space_request",
    ),
    # 25. space.request_declined — the member hears no, with the reviewer's reason.
    EventType(
        key=SPACE_REQUEST_DECLINED,
        label="Update on your space request",
        description="A reviewer declined a member's studio or cubby request.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind="space_request",
    ),
    # 26. voting.discord_reminder — a single @everyone Discord post (no email/in-app) fired
    #     in the same tick as the per-member reminder sources. Shows live standings + close date.
    #     Discord-only because the email side is handled by the per-member events (closing_soon
    #     / vote_soon); emitting one broadcast here avoids N webhook calls for N members.
    EventType(
        key=VOTING_DISCORD_REMINDER,
        label="Voting reminder to #general-member-chat",
        description="A @everyone Discord post with current standings, sent before polls close.",
        category="Voting",
        recipient=Recipients.ALL_ACTIVE_MEMBERS,
        channels=(_DISCORD_ON,),
        activity_kind=None,
    ),
    # 27. voting.results_discord — a single @everyone Discord post (no email/in-app) announcing
    #     this month's allocation. Emitted once per send_results call alongside the per-member
    #     results emails, so only on the headless fallback; the composer's results announcement
    #     posts its own embed to the channel the admin picks.
    EventType(
        key=VOTING_RESULTS_DISCORD,
        label="Funding results to #general-member-chat",
        description="A @everyone Discord post announcing this month's guild funding allocation.",
        category="Voting",
        recipient=Recipients.ALL_ACTIVE_MEMBERS,
        channels=(_DISCORD_ON,),
        activity_kind=None,
    ),
    # 27b. class_review_overdue — a class review has waited 3 days or more (#817). One plain
    #      Discord post (no mention, no email, no bell) per 3 days of waiting, routed by a
    #      DiscordWebhookRoute row to the member portal alerts channel.
    EventType(
        key="class_review_overdue",
        label="Overdue class review to the portal alerts channel",
        description="A Discord post when a submitted class has waited 3 days or more for a review decision.",
        category="Teaching",
        recipient=Recipients.CLASS_APPROVERS,
        channels=(_DISCORD_ON,),
        activity_kind=None,
    ),
    # 32b. discount_code.instructor_made — an instructor made a code for their own classes (#1184).
    #      It is live at once; the Discount Code Administrators hear after the fact, one line per
    #      code in the 8 AM digest. DiscountCode.save logs the CmsActivity, so emit logs none.
    EventType(
        key=DISCOUNT_CODE_INSTRUCTOR_MADE,
        label="An instructor made or changed a discount code",
        description="An instructor made a discount code for their own classes, or changed what one takes off, where it works or how many uses it has. It works at once; switch Active off to stop it.",
        category="Teaching",
        recipient=Recipients.DISCOUNT_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # 33. billing.charge_failed_admin — a member's monthly tab charge failed. The admin-facing
    #     half of the failure notice (the member's own ``tab_charge_failed`` bell row is a
    #     separate emit). Routes to the Billing Administrators (holders only): in-app + email,
    #     no Discord. ``activity_kind`` is None — the member-facing
    #     ``tab_charge_failed`` emit logs the single TAB_CHARGE_FAILED SiteActivity.
    EventType(
        key=BILLING_CHARGE_FAILED_ADMIN,
        label="Tab charge failed (admin alert)",
        description="A member's monthly tab charge failed — the admin heads-up to follow up.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # Roster management — staff promote / remove notices to the registrant. The email
    # goes to the registration's raw address via ``email_to`` (guest-safe, never
    # pref-gated); the REGISTRANT resolver posts the bell row to the linked member
    # when one exists — exactly the ``waitlist_spot_available`` pattern. No activity
    # row from emit: the classes app writes its own CmsActivity at each workflow point.
    EventType(
        key=WAITLIST_PROMOTED,
        label="Added from the waitlist",
        description="Staff added you to a class straight from the waitlist — you're in.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    EventType(
        key=WAITLIST_PROMOTED_PAY,
        label="Added from the waitlist (payment due)",
        description="Staff added you to a paid class from the waitlist — your seat is held; a payment link is included.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    EventType(
        key=REGISTRATION_REMOVED,
        label="Removed from a class",
        description="Staff removed your registration or waitlist spot for a class.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # registration_moved — staff reassigned this registrant to a different class. The
    # registrant did not ask for it and their old class page is now wrong, so they are
    # told which class they left, which one they are in, and when it meets. Same shape
    # as its removal sibling: REGISTRANT for the bell row, the raw address via
    # ``email_to`` so a guest with no account still hears about it.
    EventType(
        key=REGISTRATION_MOVED,
        label="Moved to another class",
        description="Staff moved your registration from one class to another.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # --- Equipment reservations (equipment-reservations spec §8, PR 2) ----------
    # equipment.reservation_confirmed — the member's own booking receipt. Operational
    # mail like orientation updates: in-app on + email FORCED, push on (via
    # _PUSH_ON_BY_DEFAULT). The email carries a calendar invite (.ics) via the emit
    # attachments. Discord stays absent on the two personal events — a personal reservation
    # is not a broadcast (and the greeting rule stays un-walked-into).
    EventType(
        key=EQUIPMENT_RESERVATION_CONFIRMED,
        label="Reservation confirmed",
        description="Your equipment reservation is set. Comes with a calendar invite.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # equipment.reservation_cancelled_by_manager — the member hears a manager freed
    # their time, with the required reason. Forced operational mail; member self
    # cancel emits nothing (no approver exists to care).
    EventType(
        key=EQUIPMENT_RESERVATION_CANCELLED_BY_MANAGER,
        label="Reservation cancelled by a manager",
        description="A manager cancelled your equipment reservation and told you why.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # equipment.reservation_made — awareness, not action (no approval exists), to the
    # equipment's managers: in-app on, email opt-in. Grouped under Admin / Permissions
    # on the settings page via the EQUIPMENT_MANAGERS recipient. The DISCORD broadcast
    # posts to the #reservations channel ONLY: the event is pinned to the Site Settings
    # discord_reservations_webhook_url (core.events.discord.SITE_CONFIG_EVENT_WEBHOOKS —
    # blank silences it, never the central notify webhook), and the emit context carries
    # no "guild" key, so the guild dual-route in emit._guild_broadcast never fires.
    EventType(
        key=EQUIPMENT_RESERVATION_MADE,
        label="New equipment reservation",
        description="A member reserved time on equipment you manage.",
        category="Spaces & Equipment",
        recipient=Recipients.EQUIPMENT_MANAGERS,
        channels=(_IN_APP_ON, _EMAIL_OFF, _DISCORD_ON),
        activity_kind=None,
    ),
    # equipment.reservation_cancelled — the member's own "you cancelled" confirmation (#456),
    # the email a self cancel lacked. Forced operational mail like the manager cancel; the
    # copy's ``late_fee_line`` carries the fee sentence and Pay link when the cancel was
    # late and is "" otherwise, so a free cancel says nothing about fees. No activity row:
    # the fee's own LATE_FEE_CHARGED row is written by the service when one is created.
    EventType(
        key=EQUIPMENT_RESERVATION_CANCELLED,
        label="Reservation cancelled",
        description="You cancelled an equipment reservation. Names the late fee when one applies.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # equipment.reservation_requested — the member's receipt for a request on equipment that
    # needs approval (#748): the time is held and a manager will decide. Forced operational
    # mail like the confirmation, without the invite (nothing is booked yet).
    EventType(
        key=EQUIPMENT_RESERVATION_REQUESTED,
        label="Reservation requested",
        description="Your request for equipment that needs a manager's approval is in. The time is held for you.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # equipment.reservation_needs_approval — the managers' ask to decide a request (#748), in
    # place of the awareness ping. Action, not awareness, so email defaults on. Same
    # EQUIPMENT_MANAGERS audience as reservation_made (#746); no Discord, a request is not news.
    EventType(
        key=EQUIPMENT_RESERVATION_NEEDS_APPROVAL,
        label="Reservation needs approval",
        description="A member asked for time on equipment you manage that needs approval. Approve or decline it.",
        category="Spaces & Equipment",
        recipient=Recipients.EQUIPMENT_MANAGERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # equipment.reservation_declined — the member hears a manager declined their request, with
    # the required reason (#748). Forced operational mail like the manager cancel.
    EventType(
        key=EQUIPMENT_RESERVATION_DECLINED,
        label="Reservation declined",
        description="A manager declined your equipment reservation request and told you why.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # equipment.reservation_message_to_member — a manager of the equipment or an admin posted a
    # message on a member's reservation (the shared thread, core.threads). A decline's or a
    # manager cancel's reason is written into the thread too, but rides in that notice and never
    # fires this. The period is the message. No activity row: the thread is the record.
    EventType(
        key=EQUIPMENT_RESERVATION_MESSAGE_TO_MEMBER,
        label="Messages about your reservation",
        description="A manager wrote on one of your equipment reservations.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # equipment.reservation_message_to_managers — a member posted a message on their reservation.
    # Goes to the EQUIPMENT_MANAGERS audience (the one reservation_needs_approval reaches, with
    # its Equipment Administrators fallback); the sender passes that set minus the author, and
    # admins are not added. The period is the message. No activity row: the thread is the record.
    EventType(
        key=EQUIPMENT_RESERVATION_MESSAGE_TO_MANAGERS,
        label="Messages on reservations",
        description="A member wrote on a reservation of equipment you manage.",
        category="Spaces & Equipment",
        recipient=Recipients.EQUIPMENT_MANAGERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # equipment.credit_granted — a manager gave the member hourly credit on one item (#787),
    # by hand or from a reservation's unused time. Good news, not an obligation, so email
    # defaults on rather than forced; a Book a Time button takes them to spend it.
    EventType(
        key=EQUIPMENT_CREDIT_GRANTED,
        label="Equipment credit given",
        description="A manager gave you hours of credit on a piece of equipment. It applies the next time you book it.",
        category="Spaces & Equipment",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.late_fee_paid — the receipt for a late cancellation fee paid through Stripe
    # Checkout (#456). Money moved, so the email is forced, like the tab receipt. No
    # activity row here: ``billing.late_fees.mark_paid`` logs LATE_FEE_PAID with the payload.
    EventType(
        key=BILLING_LATE_FEE_PAID,
        label="Late cancellation fee paid",
        description="Your receipt for a late cancellation fee you paid.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # billing.late_fee_waived — an admin, the guild's staff or the equipment's managers
    # forgave an unpaid fee (#456, part 3). The member can book again the moment it lands,
    # so the email is forced like the receipt. Who waived it is not named. No activity row
    # here: ``billing.late_fees.waive`` logs LATE_FEE_WAIVED with the reason.
    EventType(
        key=BILLING_LATE_FEE_WAIVED,
        label="Late cancellation fee waived",
        description="A late cancellation fee you owed was waived. You can book again.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # The gift certificate (#1490 part 2): the recipient's code and the buyer's receipt. Both go
    # only through ``email_to`` to an address that may have no account, so they declare no
    # channel and stay off the settings matrix, like the Eventbrite finish link.
    EventType(
        key=BILLING_GIFT_CERTIFICATE,
        label="Gift certificate",
        description="Someone bought you a Past Lives gift certificate: its amount, their message and the code.",
        category="Billing",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_GIFT_CERTIFICATE_RECEIPT,
        label="Gift certificate receipt",
        description="The buyer's receipt for a gift certificate, with its code.",
        category="Billing",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
    # billing.orientation_bill — an orientor recorded an orientation the member already took and
    # sent a bill for it (#1111): the orientation, the day, who ran it, the amount and the bill's
    # page. Money is owed, so the email is forced like the late fee notices. No activity row here:
    # ``billing.orientation_bills.send_bill`` logs ORIENTATION_BILL_SENT with the orientor as actor.
    EventType(
        key=BILLING_ORIENTATION_BILL,
        label="Orientation bill",
        description="An orientor sent you a bill for an orientation you took.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # Fines (#1676). The notice and the invoice are email only: billing.fines stamps the fine sent, or invoiced,
    # only when that email went out, so no bell may claim one that failed. No activity rows: the fine records every move.
    EventType(
        key=BILLING_FINE_NOTICE,
        label="Fine notice",
        description="You were fined: what happened, the amount and how to contest it.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_DECIDED,
        label="Contested fine decided",
        description="A fine you contested was upheld, reduced or voided.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_CANCELLED,
        label="Fine cancelled",
        description="A fine you were sent was cancelled. You owe nothing.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_INVOICE,
        label="Fine invoice",
        description="The invoice for a fine that stands, with a link to pay it.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_PAID,
        label="Fine paid",
        description="Your receipt for a fine you paid.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_CHANGED,
        label="Fine reduced or voided",
        description="A fine you owed or paid was reduced or voided.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_REFUNDED,
        label="Fine refunded",
        description="Money you paid for a fine went back to your card.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_WORK_APPROVED,
        label="Fine on hold for work",
        description="You may do a repair or other work instead of paying a fine. It is on hold until then.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_WORK_MARKED,
        label="Work on a fine marked",
        description="The work you did instead of paying a fine was marked done, or not good enough.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # These go to exactly the people billing.fines names through ``recipient_user_ids``: the admins who may
    # approve that fine, the Guild Executor (the admins when nobody holds the title), whoever marks the work on it,
    # and every admin but one it fines.
    EventType(
        key=BILLING_FINE_NEEDS_APPROVAL,
        label="Fine waiting for approval",
        description="A fine needs an admin's approval before its notice goes out.",
        category="Billing",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_CONTESTED,
        label="Fine contested",
        description="A member contested a fine. Goes to the Guild Executor, or to admins when nobody holds that title.",
        category="Billing",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_WORK_OVERDUE,
        label="Work on a fine is late",
        description="Work done instead of paying a fine is past its due date. Goes to the fine's source of authority.",
        category="Billing",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_FINE_UNPAID,
        label="Fine unpaid for 30 days",
        description="A fine is still unpaid 30 days after its invoice.",
        category="Billing",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # billing.orientation_bill_reminder — the bill email again, worded as a reminder, from the
    # daily send_orientation_bill_reminders job 7, 14 and 30 days after the bill went out (#1120).
    # Its own key, like class_reminder and event.reminder beside what they remind of: its own
    # subject, gallery card and settings row. Forced like the bill: money is still owed.
    EventType(
        key=BILLING_ORIENTATION_BILL_REMINDER,
        label="Orientation bill reminder",
        description="A reminder that a bill for an orientation you took is still unpaid.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # billing.orientation_bill_unpaid — the 30 day reminder also tells the orientor who ran it
    # (the bill's Oriented by, through orientation_runner; nobody when they have no account),
    # so a person can resend or cancel it from the Bookings tab (#1120). A per booking role
    # like INSTRUCTOR, so it stays a member topic row rather than an Admin / Permissions one.
    EventType(
        key=BILLING_ORIENTATION_BILL_UNPAID,
        label="Orientation bill still unpaid",
        description="A bill you sent for an orientation you ran is still unpaid after 30 days.",
        category="Orientations",
        recipient=Recipients.ORIENTATION_RUNNER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.payout_failed_admin — Stripe rejected an instructor or orientor share (#662).
    # Billing Administrators, once per share (the daily retries are silent); in-app + email.
    EventType(
        key=BILLING_PAYOUT_FAILED_ADMIN,
        label="Payout transfer failed (admin alert)",
        description="Stripe rejected an instructor's or orientor's share. It retries daily.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.payouts_invite — the first share a payee earns while payouts are not set up for
    # them (#662). Once per member, ever; in-app + email.
    EventType(
        key=BILLING_PAYOUTS_INVITE,
        label="Set up payouts",
        description="You earned a share and could get paid through Stripe days after you teach or sell.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.tour_credit_earned — someone the member toured or referred joined Past Lives: a $50
    # credit (#1311). Once per credit, new or backfilled; in-app, email and push all on.
    EventType(
        key=BILLING_TOUR_CREDIT_EARNED,
        label="Tour or referral credit earned",
        description="Someone you gave a tour to or referred joined Past Lives, and you earned $50.",
        category="Billing",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.tour_credit_owed_admin — a tour or referral credit waits for an admin to choose how it is paid
    # (#1311, #1896). Billing Administrators, in the 8 AM digest until it is settled or sent.
    EventType(
        key=BILLING_TOUR_CREDIT_OWED_ADMIN,
        label="Tour or referral credit owed (admin)",
        description="A $50 tour or referral credit waits for you to choose how it is paid. It is listed each morning until you do.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # billing.payout_reversal_failed_admin — taking a sent share back after a refund failed (#662,
    # part 3): Stripe refused it, so Past Lives covers the refund and the line is flagged, or Stripe
    # was unreachable for three days. Billing Administrators, once per refund; in-app + email.
    EventType(
        key=BILLING_PAYOUT_REVERSAL_FAILED_ADMIN,
        label="Share take back failed (admin alert)",
        description="A refund's share could not be taken back from the payee; Past Lives covers it.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # class_cancelled_admin_notice — an instructor cancelled their own live class and
    # paid registrations need refunds. Money never moves on an instructor click, so the
    # people who CAN refund (fog admins OR REFUNDS holders, the REFUND_AUTHORITY union)
    # get an in-app row + email pointing at the class's Registrations tab. Never fires
    # for a free class or an admin's own cancel. Per-recipient only, no broadcast.
    # Grouped under Admin / Permissions on the settings page via its recipient.
    EventType(
        key=CLASS_CANCELLED_ADMIN_NOTICE,
        label="Instructor cancelled a paid class",
        description="An instructor cancelled a live class that has paid registrations; refunds are needed.",
        category="Classes",
        recipient=Recipients.REFUND_AUTHORITY,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # class_rescheduled: the instructor moved, added or removed a date on a live class (#1186).
    # Every seat holder hears once per change, guests included through ``email_to``; the
    # REGISTRANT resolver gives a member the bell row. Email is forced: it is about a booking.
    EventType(
        key=CLASS_RESCHEDULED,
        label="Your class has new dates",
        description="The instructor moved the dates of a class you signed up for.",
        category="Classes",
        recipient=Recipients.REGISTRANT,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # class_rescheduled_lead_notice: the same change, told to the class's guild lead, or the CMS
    # Administrators for a class with no lead (#1186). A notice; nothing to approve. The sender
    # leaves out whoever made the change.
    EventType(
        key=CLASS_RESCHEDULED_LEAD_NOTICE,
        label="An instructor moved a live class",
        description="An instructor changed the dates of a live class in your guild.",
        category="Classes",
        recipient=Recipients.GUILD_LEAD_OR_CLASS_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # wiki.guild_digest_monthly — one email per guild, on the 1st, to that guild's
    # leadership (lead + every staff role, orientors included). It carries the three things
    # a lead can act on in an afternoon: pages that went up, pages due a check, and what
    # members searched for and did not find. A guild with nothing to report gets NO email,
    # so this is never a monthly reminder that nothing happened.
    #
    # It renders under "Admin / Permissions" on the settings page, not under Guilds: the
    # category drives the email's X-Category header, while GUILD_LEADERSHIP being in
    # settings_matrix.STAFF_RECIPIENTS is what picks the section. That is the right home
    # (only leadership receives it) — do not "fix" the category to move a row that is
    # already where it belongs.
    #
    # Push is offered but stays off by default (the key is absent from _PUSH_ON_BY_DEFAULT):
    # a monthly summary should not buzz a phone.
    EventType(
        key=WIKI_GUILD_DIGEST_MONTHLY,
        label="Monthly guild wiki digest",
        description=(
            "A monthly summary of your guild's wiki: new pages, pages due a check, and what "
            "members searched for and didn't find."
        ),
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # member_portal.monthly_update (#1778): last month's new features and fixes, sent by an admin
    # from the Monthly Update page. Email only, on by default, with its own row so turning it off
    # stops this email and no other; the footer's stop link and the one click List-Unsubscribe
    # header turn off this row with no sign in. Each member gets only the lines for their roles,
    # so the sender emits once per group of roles with ``recipient_user_ids``; the resolver is
    # the audience the page counts and the settings page files the row under.
    EventType(
        key=MONTHLY_UPDATE,
        label="Monthly Member Portal update",
        description="Once a month: what's new and fixed in the Member Portal, and where to tell us what you think.",
        category="Announcements",
        recipient=Recipients.ALL_ACTIVE_MEMBERS,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # member_portal.monthly_update_ready (#1778): on the 1st, every admin hears that last month's
    # Monthly Update is drafted and waiting for someone to trim it and press Send.
    EventType(
        key=MONTHLY_UPDATE_READY,
        label="Monthly Update ready to send",
        description="On the 1st: last month's Monthly Update for members is drafted and ready to review and send.",
        category="Announcements",
        recipient=Recipients.FOG_ADMINS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # The five staff emails that used to go to a fixed address list with no row on the
    # settings page (#524). Each sender now emits its flat email as a per-channel EMAIL
    # override, so subject and body are unchanged while the resolver picks the people and
    # each person's own switch decides. None declares IN_APP, so there is no bell and
    # _with_push adds no Push, exactly as before. No activity row: none of them logged one.
    #
    # class_registration_admin_notice: the Admins' copy of every new class registration,
    # which used to ride the instructor's own key. Email on by default and switchable, and
    # sent at once: #894 part 4 moved it to the 8 AM staff digest, and Felix moved it back to
    # instant on 2026-11-17 ("when someone signs up for a class, make that instant").
    EventType(
        key=CLASS_REGISTRATION_ADMIN_NOTICE,
        label="New class registration",
        description="Someone registered for a class: who, what they paid, and how full the class is.",
        category="Classes",
        recipient=Recipients.FOG_ADMINS,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # The four payment alerts: money was taken with nowhere in the app to put it, so a
    # person has to refund or re-seat by hand. Forced like refund_failed: silence is not
    # allowed while money is owed. Each emit passes a period keyed on the payment, so a
    # second alert the same day is a new slot and never swallowed as a repeat.
    EventType(
        key=CLASSES_DUPLICATE_PAYMENT_ALERT,
        label="Duplicate class payment",
        description="A class balance was paid online after it was already settled, so a refund is owed.",
        category="Classes",
        recipient=Recipients.FOG_ADMINS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    EventType(
        key=CLASSES_ORPHANED_PAYMENT_ALERT,
        label="Class payment needs a decision",
        description="A class was paid for after its registration lost the seat. Refund it or re-seat them.",
        category="Classes",
        recipient=Recipients.FOG_ADMINS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    # A paid class checkout that came up short of the credit it planned, or a Stripe dashboard refund
    # of a several-seat order the app could not split between the seats. Billing Administrators,
    # forced: money is owed one way or the other. The period is keyed on the payment or the refund.
    EventType(
        key=CLASSES_BILLING_REVIEW_ALERT,
        label="Class payment needs a billing review",
        description="A class payment or refund could not be settled on its own. Collect, refund or record it by hand.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    EventType(
        key=BILLING_LATE_FEE_ORPHAN_PAYMENT,
        label="Orphaned late fee payment",
        description="A late cancellation fee was paid online with no fee left to mark paid. Refund it in Stripe.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    EventType(
        key=MEMBERSHIP_ORIENTATION_ORPHAN_PAYMENT,
        label="Orphaned orientation payment",
        description="An orientation was paid online with no booking left to credit. Refund it in Stripe.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    # A gift certificate's payment was disputed or refunded in Stripe: the app froze what it still held,
    # and the Billing Administrators hear what was frozen and what was already spent. Forced, email only.
    EventType(
        key=BILLING_GIFT_CERTIFICATE_REVERSED,
        label="Gift certificate payment reversed",
        description="A gift certificate's payment was disputed or refunded, so what it still held was frozen.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    # A piece sale charged its card hold, but the gift code meant to pay the rest held less by then:
    # Past Lives absorbs the difference and the Billing Administrators hear it. Forced, email only.
    EventType(
        key=SELL_GIFT_CODE_SHORT,
        label="Gift code short on a piece sale",
        description="A piece sold but its gift code held less than it was to pay. Past Lives covered the rest.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_EMAIL_FORCED,),
        activity_kind=None,
    ),
    # automation.failed — a scheduled job raised and its ScheduledTaskRun was marked FAILED
    # (core.scheduled_jobs.record_run). Routes to the Webmasters (holders only). In-app, email
    # and push all default ON (push via _PUSH_ON_BY_DEFAULT): five weeks of failed reminder
    # emails once went unnoticed because nothing told anyone. The sender passes a period of
    # job + Pacific date, so a job failing every 15 minutes alerts once a day. No activity
    # row: the run history on the Automations page is the record. Category only sets the
    # X-Category header and the push channel; the settings page files the row under
    # Admin / Permissions because WEBMASTERS is a staff recipient.
    EventType(
        key=AUTOMATION_FAILED,
        label="Automation failed (webmaster alert)",
        description=(
            "An automation, such as the reminder emails, failed to run. At most one alert a day per automation."
        ),
        category="Membership",
        recipient=Recipients.WEBMASTERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # feedback.request_updated — a request sent from the Feedback page moved to Backlog, Planned,
    # Building, Live (Fixed for a bug), Not planned, Not a bug or Closed (#693, #963). One key for
    # every transition: the status and any comment written in the same save travel in the context.
    # The sender is a User, who may have no Member row. The period carries the status and a
    # timestamp, so each transition notifies once. No activity row: the status date is the record.
    EventType(
        key=FEEDBACK_REQUEST_UPDATED,
        label="Updates to your requests",
        description="Something you sent is in the backlog, planned, being built, live, not planned, not a bug or closed.",
        category="Your requests",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # feedback.request_live — a release whose changelog fragment lists the request shipped,
    # and the announce_live_requests job marked it Live (#693 part 2). Its own key because the
    # copy links the changelog entry, not the request; grouped with feedback.request_updated
    # as one settings row. The period is stable per request: the second guard behind
    # FeedbackRequest.live_notified_at.
    EventType(
        key=FEEDBACK_REQUEST_LIVE,
        label="Something you asked for is live",
        description="A release delivered a feature request or bug report you sent.",
        category="Your requests",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # feedback.comment_added — an admin wrote a comment on a request's thread, with no status
    # move in the same save (a move carries its comment in feedback.request_updated instead).
    # Every comment notifies: the period is the comment. No activity row: the thread is the
    # record. Grouped with feedback.request_updated as one settings row.
    EventType(
        key=FEEDBACK_COMMENT_ADDED,
        label="Replies to your requests",
        description="Past Lives wrote on a feature request, bug report or feedback you sent.",
        category="Your requests",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # feedback.member_replied — the sender of a request wrote a comment back. Goes to the
    # Webmasters and the request's assignee (#1678), never a settings email list; the sender
    # passes that set minus the author, so a Webmaster commenting on their own request is not
    # told about it. The period is the comment. No activity row: the thread and the inbox's
    # Member replied pill are the record.
    EventType(
        key=FEEDBACK_MEMBER_REPLIED,
        label="Replies on feedback requests",
        description=(
            "A member wrote back on a feature request, bug report or feedback they sent. "
            "Goes to the Webmasters and whoever it is assigned to."
        ),
        category="Your requests",
        recipient=Recipients.WEBMASTERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # feedback.request_assigned — an admin assigned a feedback request to one person, who may
    # then open it and answer it (#1678). FeedbackRequest.assign passes that one account; assigning
    # yourself or the person who already has it sends nothing. The period carries the assignee
    # and a timestamp, so each assignment emails once. No activity row: the request is the record.
    EventType(
        key=FEEDBACK_REQUEST_ASSIGNED,
        label="Feedback requests assigned to you",
        description="An admin handed you a feature request, bug report or feedback to answer.",
        category="Your requests",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # orientation.message_to_member — someone on the staff side (an orientor, a manager of the
    # equipment, an admin) posted a message on a member's orientation booking (the shared
    # thread, core.threads). A message written with another action that already tells the
    # member (a decline note, a move or proposal message) rides in that action's email and
    # never fires this. The period is the message. No activity row: the thread is the record.
    EventType(
        key=ORIENTATION_MESSAGE_TO_MEMBER,
        label="Messages about your orientation",
        description="An Orientor wrote on one of your orientation bookings.",
        category="Orientations",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # orientation.message_to_orientors — a member posted a message on their orientation booking.
    # Goes to the audience orientation_requested reaches, plus anyone on the staff side who has
    # written on that booking; the sender passes that set minus the author. The period is the
    # message. No activity row: the thread is the record.
    EventType(
        key=ORIENTATION_MESSAGE_TO_ORIENTORS,
        label="Messages on orientation bookings",
        description="A member wrote on an orientation booking you run.",
        category="Orientations",
        recipient=Recipients.GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # orientation.confirmed_to_lead — a guild orientation was confirmed, by Confirm, Move It Now
    # or the member accepting a proposed time (#1127). The lead and every Co-Lead (#1134) no
    # longer get the requests, so this is how they hear the outcome: who is orienting whom, for
    # what, when. Never to whoever runs it or confirmed it. Guild owned only; equipment keeps its
    # own routing. Once per booking per person. No activity row: confirming already logs
    # ORIENTATION_CONFIRMED.
    EventType(
        key=ORIENTATION_CONFIRMED_TO_LEAD,
        label="Orientation confirmed",
        description="Someone else is running an orientation in a guild you lead or co-lead.",
        category="Orientations",
        recipient=Recipients.GUILD_LEAD_AND_CO_LEADS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # orientation.waiting_to_lead — a member asked for an orientation in your guild, or on
    # equipment your guild owns (#1299). The request itself goes to the Orientors; the lead and
    # every Co-Lead get one line in the next 8 AM staff digest, dropped when the request was
    # answered or its time passed first. Email only: the digest is the nudge, so no bell; the
    # sender writes the line itself. Once per booking per person. No activity row: the request
    # already logs ORIENTATION_REQUESTED.
    EventType(
        key=ORIENTATION_WAITING_TO_LEAD,
        label="Orientation request still waiting",
        description="A line in your morning staff digest for an orientation request in your guild nobody has answered yet.",
        category="Orientations",
        recipient=Recipients.GUILD_LEAD_AND_CO_LEADS,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # class.message_to_instructors — someone on the reviewer side (a guild lead or Class
    # Reviewer, a CMS Administrator, an admin, a review link used signed out) posted a message
    # on a class's thread (the shared thread, core.threads, #975). Reaches every instructor of
    # the class but the author. A decision's note is written into the thread and rides in the
    # decision email, so it never fires this. The period is the message. No activity row: the
    # thread is the record.
    EventType(
        key=CLASS_MESSAGE_TO_INSTRUCTORS,
        label="Messages about your class",
        description="A reviewer wrote on a class you teach.",
        category="Teaching",
        recipient=Recipients.INSTRUCTOR,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # class.under_minimum — a class with a minimum signups count is still short of it a day
    # before registration closes (#1182). Every instructor of the class hears once (the period
    # is the class), with the count, the minimum and when it will be cancelled. Email is forced:
    # missing it costs the class. Fired by the enforce_class_minimums job's scheduler source.
    EventType(
        key=CLASS_UNDER_MINIMUM,
        label="Class under its minimum signups",
        description="A class you teach is short of its minimum a day before registration closes.",
        category="Teaching",
        recipient=Recipients.INSTRUCTOR,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # class.message_to_reviewers — an instructor posted a message on their class's thread
    # (#975). Goes to the audience class_review_requested reaches for the class's first gate
    # (the guild's lead and Class Reviewers, else the CMS Administrators), never widened with
    # every admin; the sender passes that set minus the author. The period is the message. No activity row: the thread is the record.
    EventType(
        key=CLASS_MESSAGE_TO_REVIEWERS,
        label="Messages on classes you review",
        description="An instructor wrote on a class you review.",
        category="Classes",
        recipient=Recipients.GUILD_LEADERSHIP_OR_CLASS_APPROVERS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # kiln.crew_replied — a crew member wrote on a maker's kiln ticket (#691), often a question
    # before the piece goes in. The maker may be a class guest; their account is the User.
    # The period is the reply, so every message notifies once. No activity row: the thread
    # on the ticket is the record.
    EventType(
        key=KILN_CREW_REPLIED,
        label="Messages from the kiln crew",
        description="The Ceramics Guild crew wrote on one of your kiln tickets.",
        category="Kiln tickets",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # kiln.maker_replied — a maker wrote on their kiln ticket (#691). Goes to the kiln crew
    # (the kiln guild's lead and staff); the sender passes that set minus the author, so a
    # crew member writing on their own ticket is not told about it.
    EventType(
        key=KILN_MAKER_REPLIED,
        label="Replies on kiln tickets",
        description="A maker wrote on a kiln ticket. Goes to the Ceramics Guild's lead and staff.",
        category="Kiln tickets",
        recipient=Recipients.KILN_CREW,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # kiln.ready_for_pickup — the crew unloaded a firing with the maker's pieces in it (#691
    # part 3). One notice per maker per firing, listing every piece of theirs and any note
    # the crew wrote on one that did not come out right. The same key carries a piece sent
    # back to the queue, so a maker with one of each still gets one notice; the headline says
    # which. The period is the firing. Reaches class guests (the maker's account is the User).
    # No activity row: the firing and the ticket are the record.
    EventType(
        key=KILN_READY_FOR_PICKUP,
        label="Ready for pickup",
        description="Your kiln pieces came out of a firing, or went back to the queue with a note from the crew.",
        category="Kiln tickets",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # kiln.ticket_deleted — a crew member or site admin deleted a maker's kiln ticket (#1025),
    # usually a piece that broke, with a note saying why. The ticket is gone, so the notice
    # carries the note and the piece in words (firing, count, clay) and links to My Tickets.
    # A maker deleting their own ticket is never told. The period is the ticket's number, so
    # it notifies once. Reaches class guests (the maker's account is the User). No activity row.
    EventType(
        key=KILN_TICKET_DELETED,
        label="Deleted kiln tickets",
        description="The kiln crew or a site admin deleted one of your kiln tickets and told you why.",
        category="Kiln tickets",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # kiln.use_report_monthly — the Kiln Use Overview (#1228): on the 1st, last month's bisque
    # and glaze runs, pieces fired and kiln space per maker, clay and glaze, to the kiln crew
    # (the Ceramics Guild's lead and staff; site admins who are not on the guild are not told).
    # A month with no firing unloaded sends nothing. The email is the structural shell in
    # templates/kiln/emails/kiln_use_report.*, sent by kiln.services.send_kiln_use_report; the
    # period is the month. Push stays off by default: a monthly report should not buzz a phone.
    EventType(
        key=KILN_USE_REPORT_MONTHLY,
        label="Monthly Kiln Use Overview",
        description="On the 1st, last month's kiln runs and how much kiln space each maker, clay and glaze used.",
        category="Kiln tickets",
        recipient=Recipients.KILN_CREW,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.booked: a visitor booked a facility tour on tours.pastlives.space (#948). Goes to
    # the tour's guide (email, bell and push), or the admins when the tour has no guide (#949:
    # only an admin can see or act on it). The email is the structural shell in templates/tours/emails/guide_booked.*.
    EventType(
        key=TOUR_BOOKED,
        label="New tour booked",
        description="A visitor booked one of the facility tours you give.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.visitor_changed: a visitor moved or cancelled their tour from the email links
    # (#948). The guide hears every one, by email and bell.
    EventType(
        key=TOUR_VISITOR_CHANGED,
        label="Tour moved or cancelled",
        description="A visitor moved or cancelled one of your facility tours.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.trade: a trade between guides (#1308). Goes to the guide a trade waits on (offered a tour,
    # or asked to give one up by a guide who wants to take it) and back to whoever made it (accepted,
    # approved, declined, withdrawn). Bell and push always; an offer, an ask and a decline also email
    # (templates/tours/emails/guide_trade.*). Every link opens the tour's row on Upcoming.
    EventType(
        key=TOUR_TRADE,
        label="Tour trades",
        description="Another guide offered you a tour, asked to take one of yours, or answered your trade.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.checked_in: the visitor checked in at the front desk kiosk (#950). The tour's guide,
    # or the admins when it has none, like tour.booked. Email, bell and push: a guide whose push
    # is off or missed still hears the visitor is waiting (Felix, feedback request 44, #1362).
    # The email is the structural shell in templates/tours/emails/guide_checked_in.*.
    EventType(
        key=TOUR_CHECKED_IN,
        label="Your tour is here",
        description="A visitor checked in at the front desk for one of your facility tours.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.note_added: a Tour Guide or an admin wrote a note on a booking (#1274). Goes to the tour's
    # guide (or the admins when it has none) and everyone else who wrote a note on it, minus the
    # author; the sender passes that set (TourBookingNote.staff_user_ids). Bell only: the note is
    # read on the Tours page. The period is the note.
    EventType(
        key=TOUR_NOTE_ADDED,
        label="Notes on tours",
        description="Someone wrote a note on one of your facility tours, or on one you wrote a note on.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),
    # tour.calendar_busy: a Tour Guide's connected Google Calendar now shows them busy during one of
    # their booked tours (#951). The tour stays booked; the guide decides. Bell only, once per booking
    # and start (tours.calendar_sync.alert_busy_conflicts).
    EventType(
        key=TOUR_CALENDAR_BUSY,
        label="Busy during a booked tour",
        description="Your Google Calendar now shows you busy during one of your booked facility tours.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),
    # tour.calendar_broken: Google stopped accepting a Tour Guide's calendar connection (revoked or
    # expired, #951). Email and bell, once per breakage: their hours are offered as if unconnected
    # until they reconnect on My Hours. The email is templates/tours/emails/guide_calendar_broken.*.
    EventType(
        key=TOUR_CALENDAR_BROKEN,
        label="Google Calendar needs reconnecting",
        description="Google stopped accepting the calendar you connected for facility tours.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # tour.calendar_gone: the calendar a Tour Guide picked for tours was deleted or is no longer theirs
    # (#951). Tours go to their main calendar from then on. Bell only, once per calendar lost
    # (tours.calendar_sync.chosen_calendar_gone).
    EventType(
        key=TOUR_CALENDAR_GONE,
        label="Tours calendar gone",
        description="The Google Calendar you picked for tours is gone, so tours go to your main calendar.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),
    # tour.calendar_unread: a Tour Guide's connected Google Calendar has not been read for over an
    # hour (#951: Google slow or failing), so busy times may be out of date. Bell only, once per
    # stretch unread (tours.calendar_sync.tell_guides_unread); the Webmasters' job alert stays.
    EventType(
        key=TOUR_CALENDAR_UNREAD,
        label="Google Calendar not read",
        description="We could not read your Google Calendar for over an hour, so busy times may be out of date.",
        category="Tours",
        recipient=Recipients.TOUR_GUIDES,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),
    # tour.visitor_update: the visitor's confirmation, moved, cancelled and reminder emails
    # (#948), each with a calendar invite. A visitor usually has no account, so every send is
    # addressed by email_to with no per user fan out; no channel is declared, which keeps it
    # off the settings matrix like the guild welcome.
    EventType(
        key=TOUR_VISITOR_UPDATE,
        label="Your facility tour",
        description="A visitor's tour confirmation, reminder, and the emails when it moves or is cancelled.",
        category="Tours",
        recipient=Recipients.SINGLE_USER,
        channels=(),
        activity_kind=None,
    ),
    # guild.needs_attention — the daily Needs attention check found a guild breaking one of its
    # rules (#953), such as nothing coming up. The guild's lead and staff get an inbox item that
    # clears itself once it is fixed. Inbox only: no email, no digest, no Discord.
    EventType(
        key=GUILD_NEEDS_ATTENTION,
        label="Your guild needs attention",
        description="Your guild has something to set up, such as its next meeting.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),  # Cubby rentals (#978): the renter's own news about their monthly subscription. Bell on,
    # email forced (it is about their money). Sent from membership.cubby_rentals with the
    # membership/emails/cubby_*.{txt,html} bodies, each once through its period.
    EventType(
        key=CUBBIES_RENTED,
        label="Your cubby is rented",
        description="You rented a guild cubby and your monthly payment started.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=CUBBIES_PAYMENT_FAILED,
        label="Cubby payment didn't go through",
        description="A monthly charge for your cubby failed. Update your card to keep it.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=CUBBIES_RENTAL_ENDED,
        label="Your cubby rental ended",
        description="Your cubby rental ended and you won't be charged again.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    EventType(
        key=CUBBIES_RENTAL_REFUNDED,
        label="Cubby payment refunded",
        description="The cubby wasn't free by the time your payment went through, so it was refunded.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # Cubby rentals for the guild's lead and staff (#979), copy mode, from membership.cubby_rentals.
    # A new rental is bell only by default; Past Due waits for the 8 AM digest, which drops it
    # once the rental is paid; an ended rental emails at once, since its shelf needs clearing.
    EventType(
        key=CUBBIES_RENTAL_STARTED,
        label="A member rented a guild cubby",
        description="Someone rented one of your guild's cubbies, or guild staff assigned one.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_OFF),
        activity_kind=None,
    ),
    EventType(
        key=CUBBIES_RENTAL_PAST_DUE,
        label="A cubby rental is past due",
        description="A monthly charge for one of your guild's cubbies didn't go through.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    EventType(
        key=CUBBIES_STAFF_RENTAL_ENDED,
        label="A cubby rental ended",
        description="A rental of one of your guild's cubbies ended, so its shelf needs clearing.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # #1577: a cubby's subscription was changed on Stripe into something its rental can't mirror,
    # so the rental keeps its price until staff change it back or end the rental. Once per change.
    EventType(
        key=CUBBIES_RENTAL_UNFOLLOWABLE,
        label="A cubby subscription changed on Stripe",
        description="A subscription for one of your guild's cubbies was changed on Stripe to something the portal can't follow.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # The cubby waitlist (#980): a cubby opened and you were first in line. Bell on, email forced
    # (the member asked to hear). Sent once per entry from membership.cubby_waitlist with the
    # membership/emails/cubby_waitlist_opened.{txt,html} body.
    EventType(
        key=CUBBIES_WAITLIST_OPENED,
        label="A cubby opened for you",
        description="A cubby opened in a guild whose waitlist you joined. Whoever rents it first gets it.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # A new guild lead or staffer (#1076): their Guild Staff Tools and the rules for using them.
    # Bell on, email forced (it is how they learn the rules), once per grant from
    # membership.staff_onboarding with the membership/emails/guild_staff_welcome.{txt,html} body.
    EventType(
        key=GUILD_STAFF_WELCOME,
        label="Welcome to Guild Staff Tools",
        description="You were made a guild lead or staff member. Your tools and the rules for running your guild.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # A permission turned on for you (#1163): by someone else (an admin capability, Instructor, the
    # Admin role or a guild's Class Reviewer), or by you on a self serve page (Become a Tour Guide,
    # #1278). Bell on, email forced (nobody should hold a duty they do not know about), one per save
    # from membership.permission_grants with the membership/emails/permission_granted.{txt,html} body.
    # Only the member hears; admins see a self serve grant in the Activity Log.
    EventType(
        key=PERMISSION_GRANTED,
        label="Permission granted",
        description="A permission was turned on for you, by an admin or by you. What it lets you do and where to go.",
        category="Membership",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_FORCED),
        activity_kind=None,
    ),
    # A Reconnect Discord nudge (#1239): the member linked Discord before #1138 and never landed on
    # the server. Sent once per nudge by manage.py nudge_discord_reconnect --send (membership.
    # discord_reconnect) with the membership/emails/discord_reconnect.{txt,html} body; the bell and
    # the email's button start the connect flow. Both switchable, like an invite.
    EventType(
        key=MEMBERSHIP_DISCORD_RECONNECT,
        label="Reconnect Discord",
        description="You linked Discord but are not on the Past Lives server yet. Reconnect to join it.",
        category="Membership",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # A guild invite (#1137): the guild's lead, staff or an admin asked you to join. Bell and email
    # on, both switchable (an invitation, not something you must hear), once per invite from
    # membership.guild_invites with the membership/emails/guild_invite.{txt,html} body. Nobody joins
    # until they tap Join on the guild page's invite banner.
    EventType(
        key=GUILD_INVITED,
        label="Invited to join a guild",
        description="A guild's lead, staff or an admin invited you to join the guild.",
        category="Guilds",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # polls.email_poll_live (#1142 part 2): a poll sent from Email Members opened. One email per
    # recipient, because each carries that member's own answer link. Email only: no bell and no
    # push (posting a poll as a push is out of scope). Switchable here, and EmailPoll.deliver also
    # skips anyone who turned off the makerspace announcement email.
    EventType(
        key=POLLS_EMAIL_POLL_LIVE,
        label="A poll was sent to you",
        description="Someone sent you a poll from Email Members, with a link to answer it.",
        category="Announcements",
        recipient=Recipients.SINGLE_USER,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # polls.email_poll_reminder (#1142 part 4): the one reminder a sender may ask for, to recipients
    # who have not answered, from the send_email_poll_reminders job. Email only, like the live email.
    EventType(
        key=POLLS_EMAIL_POLL_REMINDER,
        label="A poll you have not answered closes soon",
        description="A reminder to answer a poll sent to you from Email Members before it closes.",
        category="Announcements",
        recipient=Recipients.SINGLE_USER,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # guild.mailing_list_unsubscribed (#1763): a guest pressed Unsubscribe on a guild email's footer line. The
    # guild's lead and staff get a bell notice and an email, each switchable, once per opt out from
    # membership.guild_mailing_list with the membership/emails/guild_mailing_list_unsubscribed.{txt,html} body, so
    # nobody adds the address back by accident (the list refuses it anyway). No Discord.
    EventType(
        key=GUILD_MAILING_LIST_UNSUBSCRIBED,
        label="Someone unsubscribed from your guild's mailing list",
        description="A person outside the guild left your guild's mailing list from the link in its emails.",
        category="Guilds",
        recipient=Recipients.GUILD_LEADERSHIP,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # council.notes_posted (#1359): a guild officer or an admin posted the Council Meeting's notes on Home's Guild
    # Officers tab. Every active guild lead and staffer gets a bell notice and an email, each switchable, once per
    # note from membership.council_notes with the membership/emails/council_notes_posted.{txt,html} body. An edit or
    # a delete sends nothing. No Discord: the notes are for officers only.
    EventType(
        key=COUNCIL_NOTES_POSTED,
        label="Council Meeting notes posted",
        description="Someone posted notes from the Council Meeting, the meeting of guild leads and staff.",
        category="Guilds",
        recipient=Recipients.ALL_GUILD_LEADS,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # council.meeting_reminder (#1737): an Email reminder on the Council Reminders page fell due before a Council
    # Meeting. Every active guild lead and staffer gets one email per reminder and meeting date, from
    # membership.council_reminders with the membership/emails/council_meeting_reminder.{txt,html} body; each can turn
    # it off. The Discord reminders post in #leadership-general with the bot and nobody opts out of them.
    EventType(
        key=COUNCIL_MEETING_REMINDER,
        label="Council Meeting reminders",
        description="A reminder before each Council Meeting, the meeting of guild leads and staff.",
        category="Guilds",
        recipient=Recipients.ALL_GUILD_LEADS,
        channels=(_EMAIL_ON,),
        activity_kind=None,
    ),
    # sell.piece_sold (#1484 part 5): a Shopper bought a piece. Each of its artists hears once per sale, by bell,
    # email and push (on by default, each switchable), from sell.notices.notify_sold with the
    # sell/emails/piece_sold.{txt,html} body: the price, and about what their share is and when it is paid.
    EventType(
        key=SELL_PIECE_SOLD,
        label="Your piece sold",
        description="Someone bought a piece you sell. The price, and about what your share is and when it is paid.",
        category="Sell Your Work",
        recipient=Recipients.SINGLE_USER,
        channels=(_IN_APP_ON, _EMAIL_ON),
        activity_kind=None,
    ),
    # sell.piece_sold_admin (#1484 part 5): the same sale as a bell item for the Billing Administrators.
    EventType(
        key=SELL_PIECE_SOLD_ADMIN,
        label="A piece sold",
        description="A Shopper bought a member's piece from a shelf.",
        category="Billing",
        recipient=Recipients.BILLING_APPROVERS,
        channels=(_IN_APP_ON,),
        activity_kind=None,
    ),
    # sell.piece_receipt (#1584): the Shopper's receipt, once per sale, from sell.notices.notify_sold to the
    # email they gave Stripe Checkout, with the sell/emails/piece_receipt.{txt,html} body. A Shopper may have
    # no account, so it goes by email_to with no bell, as a gift certificate's receipt does.
    EventType(
        key=SELL_PIECE_RECEIPT,
        label="Piece receipt",
        description="The Shopper's receipt for a piece they bought: the piece, the price and its artists.",
        category="Sell Your Work",
        recipient=Recipients.REGISTRANT,
        channels=(),
        activity_kind=None,
    ),
]


# Events whose per-person email waits for the 8 AM staff digest (#894): requests that ask
# a staff member to act. Each one has a still-open check in core.events.resolvers.
_DIGEST_EMAIL_EVENTS: frozenset[str] = frozenset(
    {
        "class_review_requested",
        # Part 3: the other staff requests.
        "space.lease_requested",
        "space.cubby_requested",
        # #1184: a heads up, not a request; nothing decides it, so every line goes out.
        "discount_code.instructor_made",
        "event.submitted",
        "wiki.page_reported",
        "wiki.page_proposed",
        # #979: a Past Due cubby rental, dropped from the digest once it is paid.
        "cubbies.rental_past_due",
        # #894 part 4: FYI notices nothing decides, so every line goes out. Each emit's
        # period names its own signup or reservation, one line apiece. The admins' class
        # registration notice was here too until Felix made it instant again (2026-11-17).
        "new_member_joined",
        "equipment.reservation_made",
        # #1299: an orientation request nobody answered, for the guild lead and Co-Leads.
        "orientation.waiting_to_lead",
        # #1311: a tour or referral credit waiting for a choice, every morning until it is made (#1896).
        "billing.tour_credit_owed_admin",
    }
)


def _with_email_delivery(event: EventType) -> EventType:
    """Mark the :data:`_DIGEST_EMAIL_EVENTS` as digest; every other event stays instant."""
    if event.key in _DIGEST_EMAIL_EVENTS:
        return replace(event, email_delivery=EmailDelivery.DIGEST)
    return event


def _assemble_events() -> list[EventType]:
    """Seed from legacy triggers, then apply the Phase-6 net-new events.

    A new event whose key matches a seeded one REPLACES it (so the announcement
    events carry their role×scope resolver + Discord channel instead of the Phase-1
    structural copy); a new event with a fresh key is appended. The result keeps the
    legacy catalogue order, with brand-new keys after it.
    """
    events = _seed_from_triggers()
    by_key = {e.key: i for i, e in enumerate(events)}
    for new_event in _NEW_EVENTS:
        if new_event.key in by_key:
            events[by_key[new_event.key]] = new_event
        else:
            events.append(new_event)
    return [_with_email_delivery(_with_push(event)) for event in events]


EVENTS: list[EventType] = _assemble_events()

_BY_KEY: dict[str, EventType] = {e.key: e for e in EVENTS}


def get_event(key: str) -> EventType:
    """Return the :class:`EventType` for ``key``. Raises ``KeyError`` if unknown.

    Fails loudly (no silent fallback) so an unregistered event key surfaces at
    emit time rather than silently delivering nothing.
    """
    return _BY_KEY[key]


class _HasEventKey(Protocol):
    event_key: str


_KeyedRow = TypeVar("_KeyedRow", bound=_HasEventKey)


def registered_rows(rows: Iterable[_KeyedRow]) -> list[_KeyedRow]:
    """``rows`` without those whose ``event_key`` is no longer registered, order kept.

    A queued row outlives the event it was queued for when that event is retired (#1113 took
    ``meeting.item_proposed`` out), and every reader that labels or judges a row looks its key
    up with :func:`get_event`, which fails loudly. The readers of stored rows (the 8 AM staff
    digest, the Email Queue tab) pass them through here first, so a retired key is skipped and
    the rest still send and render; the row itself is left alone.
    """
    return [row for row in rows if row.event_key in _BY_KEY]


def all_events() -> list[EventType]:
    """All registered events, in catalogue (legacy trigger) order."""
    return list(EVENTS)
