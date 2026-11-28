from __future__ import annotations

import itertools
from datetime import date, time, timedelta
from decimal import Decimal

import factory
from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals

from membership.models import (
    AnnouncementDraft,
    CommunityEvent,
    EventImage,
    DiscordGuildEmoji,
    Equipment,
    EquipmentHours,
    EquipmentReservation,
    EquipmentStaffMembership,
    EventRSVP,
    Floorplan,
    FundingSnapshot,
    Guild,
    GuildAnnouncement,
    GuildFAQItem,
    GuildLink,
    GuildMailingListEmail,
    GuildMeetingNote,
    GuildMeetingNoteAttachment,
    GuildMembership,
    GuildOrientationSettings,
    GuildStaffMembership,
    HelpCategory,
    LeadershipBadge,
    LeadershipListing,
    LeadershipRole,
    LeadershipTab,
    Lease,
    Location,
    MapHotspot,
    Meeting,
    MeetingActionItem,
    MeetingAgendaItem,
    MeetingAttendee,
    MeetingItemProposal,
    Member,
    MemberContact,
    MemberEmail,
    MembershipPlan,
    MemberSkill,
    OrgFAQItem,
    OrgInfoPage,
    OrgLink,
    OrientationAvailability,
    OrientationAvailabilityBlock,
    OrientationBooking,
    OrientationRecord,
    OrientationSlot,
    OrientationType,
    Skill,
    SkillCategory,
    SlideshowSlide,
    SlideshowZone,
    Space,
    SpaceRequest,
    VotePreference,
    WikiArticle,
    WikiAttachment,
    WikiDraft,
    WikiEditLock,
    WikiPage,
    WikiPageFact,
    WikiReport,
    WikiRevision,
    WikiSearchMiss,
    WikiWantedPage,
    normalize_wiki_ask,
)


class MembershipPlanFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MembershipPlan

    name = factory.Sequence(lambda n: f"Plan {n}")
    monthly_price = Decimal("150.00")


@mute_signals(post_save)
class MemberFactory(factory.django.DjangoModelFactory):
    # post_save is muted so the going-forward ``auto_provision_member_user`` signal
    # does NOT auto-provision a User for every factory-built ACTIVE member — the
    # default factory member stays unlinked (``user=None``), matching the behaviour
    # tests have always relied on. Specs that exercise auto-provisioning create the
    # member without this mute (via ``Member.objects.create``).
    class Meta:
        model = Member

    membership_plan = factory.SubFactory(MembershipPlanFactory)
    full_legal_name = factory.Faker("name")
    _pre_signup_email = factory.Sequence(lambda n: f"member{n}@example.com")
    status = Member.Status.ACTIVE
    join_date = date(2024, 1, 1)
    # Directory-facing specs usually need a listed peer. This is a fixture convenience,
    # not the product default: newly provisioned members start hidden.
    show_in_directory = True


class MemberEmailFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MemberEmail

    member = factory.SubFactory(MemberFactory)
    email = factory.Sequence(lambda n: f"alias{n}@example.com")


class MemberContactFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MemberContact

    member = factory.SubFactory(MemberFactory)
    label = factory.Sequence(lambda n: f"Contact {n}")
    value = "https://example.com"
    kind = MemberContact.Kind.OTHER


class LeadershipTabFactory(factory.django.DjangoModelFactory):
    """A People tab by default; pass ``kind=LeadershipTab.Kind.GUILD_LEADS`` for the one Guild Leads tab."""

    class Meta:
        model = LeadershipTab

    title = factory.Sequence(lambda n: f"Tab {n}")
    kind = LeadershipTab.Kind.PEOPLE
    sort_order = factory.Sequence(lambda n: n)


class LeadershipListingFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = LeadershipListing

    tab = factory.SubFactory(LeadershipTabFactory)
    member = factory.SubFactory(MemberFactory)
    is_listed = True


class LeadershipRoleFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = LeadershipRole

    listing = factory.SubFactory(LeadershipListingFactory)
    title = factory.Sequence(lambda n: f"Role {n}")
    email = ""


class LeadershipBadgeFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = LeadershipBadge

    label = factory.Sequence(lambda n: f"Badge {n}")
    color = "#092E4C"


class SpaceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Space

    space_id = factory.Sequence(lambda n: f"S-{n:03d}")
    space_type = Space.SpaceType.STUDIO
    status = Space.Status.AVAILABLE
    sublet_guild = None


class GuildFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Guild
        django_get_or_create = ("name",)

    name = factory.Sequence(lambda n: f"Guild {n}")
    is_active = True


class ShelfUnitFactory(factory.django.DjangoModelFactory):
    """A guild's 3 by 4 shelf unit (#977)."""

    class Meta:
        model = "membership.ShelfUnit"

    guild = factory.SubFactory(GuildFactory)
    name = factory.Sequence(lambda n: f"Shelf {n}")
    rows = 3
    columns = 4


class CubbyFactory(factory.django.DjangoModelFactory):
    """A one square cubby at the unit's top left by default (#977); pass row, column, width, height."""

    class Meta:
        model = "membership.Cubby"

    unit = factory.SubFactory(ShelfUnitFactory)
    label = factory.Sequence(lambda n: f"C{n}")
    row = 1
    column = 1


class CubbyRentalFactory(factory.django.DjangoModelFactory):
    """An Active cubby rental at $22 a month, billing through a subscription whose month ends in 30 days (#978)."""

    class Meta:
        model = "membership.CubbyRental"

    cubby = factory.SubFactory(CubbyFactory)
    member = factory.SubFactory("tests.membership.factories.MemberFactory")
    status = "active"
    amount_cents = 2200
    start_date = factory.LazyFunction(timezone.localdate)
    current_period_end = factory.LazyFunction(lambda: timezone.now() + timedelta(days=30))
    stripe_customer_id = factory.Sequence(lambda n: f"cus_rent{n}")
    stripe_subscription_id = factory.Sequence(lambda n: f"sub_rent{n}")
    stripe_subscription_item_id = factory.Sequence(lambda n: f"si_rent{n}")
    stripe_product_id = factory.Sequence(lambda n: f"prod_rent{n}")


class CubbyPaymentFactory(factory.django.DjangoModelFactory):
    """One paid invoice of a cubby rental (#978)."""

    class Meta:
        model = "membership.CubbyPayment"

    rental = factory.SubFactory(CubbyRentalFactory)
    stripe_invoice_id = factory.Sequence(lambda n: f"in_rent{n}")
    stripe_payment_intent_id = factory.Sequence(lambda n: f"pi_rent{n}")
    amount_cents = 2200
    paid_at = factory.LazyFunction(timezone.now)


class LocationFactory(factory.django.DjangoModelFactory):
    """An active location with no guild by default (#616). Pass ``guild=`` to make it a guild's area."""

    class Meta:
        model = Location

    name = factory.Sequence(lambda n: f"Location {n}")
    guild = None
    is_active = True


class GuildFAQItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildFAQItem

    guild = factory.SubFactory(GuildFactory)
    question = factory.Sequence(lambda n: f"Question {n}?")
    answer = "An answer."


class GuildLinkFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildLink

    guild = factory.SubFactory(GuildFactory)
    label = factory.Sequence(lambda n: f"Link {n}")
    url = "https://example.com"


class GuildMailingListEmailFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildMailingListEmail

    guild = factory.SubFactory(GuildFactory)
    email = factory.Sequence(lambda n: f"custom{n}@example.com")


class OrgInfoPageFactory(factory.django.DjangoModelFactory):
    """The Space & Org Info page is a pk=1 singleton — always returns/updates the one row."""

    class Meta:
        model = OrgInfoPage

    @classmethod
    def _create(cls, model_class, *args, **kwargs):
        obj = model_class.load()
        for field, value in kwargs.items():
            setattr(obj, field, value)
        obj.save()
        return obj


class OrgFAQItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OrgFAQItem

    page = factory.SubFactory(OrgInfoPageFactory)
    question = factory.Sequence(lambda n: f"Org question {n}?")
    answer = "An answer."


class OrgLinkFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OrgLink

    page = factory.SubFactory(OrgInfoPageFactory)
    label = factory.Sequence(lambda n: f"Org link {n}")
    url = "https://example.com"


class HelpCategoryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = HelpCategory

    name = factory.Sequence(lambda n: f"Help category {n}")


class WikiArticleFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = WikiArticle
        skip_postgeneration_save = True

    page = factory.SubFactory(OrgInfoPageFactory)
    title = factory.Sequence(lambda n: f"Wiki guide {n}")
    body = "How this part of the space works."


class GuildAnnouncementFactory(factory.django.DjangoModelFactory):
    """A guild announcement. Defaults to PUBLISHED (a lead's direct post).

    Use the ``pending`` / ``changes_requested`` / ``declined`` traits for member-proposal
    states, and pass ``submitted_by=<user>`` for the proposer.
    """

    class Meta:
        model = GuildAnnouncement

    guild = factory.SubFactory(GuildFactory)
    title = factory.Sequence(lambda n: f"Announcement {n}")
    body = "Body text."

    class Params:
        pending = factory.Trait(moderation_state=GuildAnnouncement.ModerationState.PENDING)
        changes_requested = factory.Trait(moderation_state=GuildAnnouncement.ModerationState.CHANGES_REQUESTED)
        declined = factory.Trait(moderation_state=GuildAnnouncement.ModerationState.DECLINED)


class GuildMeetingNoteFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildMeetingNote

    guild = factory.SubFactory(GuildFactory)
    meeting_date = date(2026, 6, 1)
    title = factory.Sequence(lambda n: f"Meeting {n}")
    body = ""


class GuildMeetingNoteAttachmentFactory(factory.django.DjangoModelFactory):
    """Defaults to a link attachment. Use the ``file`` trait for an uploaded file.

    Exactly one of file / url is ever set — the model's XOR constraint requires it.
    """

    class Meta:
        model = GuildMeetingNoteAttachment

    note = factory.SubFactory(GuildMeetingNoteFactory)
    label = factory.Sequence(lambda n: f"Attachment {n}")
    url = "https://docs.example.com/agenda"
    file = ""

    class Params:
        file_doc = factory.Trait(
            url="",
            file=factory.LazyFunction(lambda: SimpleUploadedFile("agenda.pdf", b"%PDF-1.4 test", "application/pdf")),
        )


class UserFactory(factory.django.DjangoModelFactory):
    """A bare auth User — for ``submitted_by`` / ``reviewed_by`` on proposals."""

    class Meta:
        model = User

    username = factory.Sequence(lambda n: f"eventuser{n}")
    email = factory.LazyAttribute(lambda o: f"{o.username}@example.com")


class CommunityEventFactory(factory.django.DjangoModelFactory):
    """A FOG-native community event. Defaults to a guild meeting (guild set).

    Use the ``community`` / ``lead_meeting`` traits for the makerspace-wide variants (which
    null the guild; a lead meeting must have none), ``guild_hosted`` for a general event a
    guild hosts (the fourth shape #505 opened up), and the ``pending`` / ``declined`` traits
    for member-proposal moderation states.
    """

    class Meta:
        model = CommunityEvent

    guild = factory.SubFactory(GuildFactory)
    event_type = CommunityEvent.EventType.GUILD_MEETING
    title = factory.Sequence(lambda n: f"Event {n}")
    starts_at = factory.LazyFunction(lambda: timezone.now() + timedelta(days=7))
    ends_at = factory.LazyAttribute(lambda o: o.starts_at + timedelta(hours=2))
    recurrence = CommunityEvent.Recurrence.NONE

    class Params:
        guild_meeting = factory.Trait(event_type=CommunityEvent.EventType.GUILD_MEETING)
        community = factory.Trait(event_type=CommunityEvent.EventType.COMMUNITY, guild=None)
        guild_hosted = factory.Trait(event_type=CommunityEvent.EventType.COMMUNITY)
        lead_meeting = factory.Trait(event_type=CommunityEvent.EventType.LEAD_MEETING, guild=None)
        studio_hours = factory.Trait(
            event_type=CommunityEvent.EventType.STUDIO_HOURS,
            recurrence=CommunityEvent.Recurrence.WEEKLY,
        )
        pending = factory.Trait(
            moderation_state=CommunityEvent.ModerationState.PENDING,
            submitted_by=factory.SubFactory(UserFactory),
        )
        declined = factory.Trait(
            moderation_state=CommunityEvent.ModerationState.DECLINED,
            submitted_by=factory.SubFactory(UserFactory),
            reviewed_by=factory.SubFactory(UserFactory),
            review_notes="Not a fit right now.",
        )
        pushed = factory.Trait(
            google_event_id=factory.Sequence(lambda n: f"gevent{n}"),
            google_calendar_id="cal@group.calendar.google.com",
            google_ical_uid=factory.Sequence(lambda n: f"gevent{n}@google.com"),
            sync_state=CommunityEvent.SyncState.SYNCED,
        )


class EventImageFactory(factory.django.DjangoModelFactory):
    """One gallery photo on a community event (#831), a real 4 by 4 PNG the normalising save can decode."""

    class Meta:
        model = EventImage

    event = factory.SubFactory(CommunityEventFactory)
    image = factory.django.ImageField(width=4, height=4, color="red")
    alt_text = ""
    sort_order = 0


class EventRSVPFactory(factory.django.DjangoModelFactory):
    """One member's RSVP to a community event; the ``guest`` trait makes it someone with no account (#831)."""

    class Meta:
        model = EventRSVP

    event = factory.SubFactory(CommunityEventFactory)
    member = factory.SubFactory(MemberFactory)

    class Params:
        guest = factory.Trait(
            member=None,
            name=factory.Sequence(lambda n: f"Guest {n}"),
            email=factory.Sequence(lambda n: f"guest{n}@example.com"),
            source=EventRSVP.Source.SITE,
        )


class MeetingFactory(factory.django.DjangoModelFactory):
    """A draft guild Monthly meeting a week out. Pass ``guild=None`` for the council
    scope, ``scheduled_date=None`` for an undated draft; the ``approved`` trait locks it."""

    class Meta:
        model = Meeting

    guild = factory.SubFactory(GuildFactory)
    scheduled_date = factory.LazyFunction(lambda: timezone.localdate() + timedelta(days=7))

    class Params:
        approved = factory.Trait(
            status=Meeting.Status.APPROVED,
            approved_by=factory.SubFactory(UserFactory),
            approved_at=factory.LazyFunction(timezone.now),
        )
        published = factory.Trait(
            status=Meeting.Status.PUBLISHED,
        )


class MeetingAgendaItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MeetingAgendaItem

    meeting = factory.SubFactory(MeetingFactory)
    name = factory.Sequence(lambda n: f"Topic {n}")


class MeetingActionItemFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MeetingActionItem

    item = factory.SubFactory(MeetingAgendaItemFactory)
    name = factory.Sequence(lambda n: f"Action {n}")


class MeetingAttendeeFactory(factory.django.DjangoModelFactory):
    """A roster-member attendance row by default. Use the ``guest`` trait for a
    free-text guest (member XOR guest_name is a check constraint)."""

    class Meta:
        model = MeetingAttendee

    meeting = factory.SubFactory(MeetingFactory)
    member = factory.SubFactory(MemberFactory)
    guest_name = ""

    class Params:
        guest = factory.Trait(member=None, guest_name=factory.Sequence(lambda n: f"Guest {n}"))


class MeetingItemProposalFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MeetingItemProposal

    meeting = factory.SubFactory(MeetingFactory)
    title = factory.Sequence(lambda n: f"Proposed topic {n}")
    why = "It needs a decision."
    proposed_by = factory.SubFactory(UserFactory)


class GuildMembershipFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildMembership

    guild = factory.SubFactory(GuildFactory)
    member = factory.SubFactory(MemberFactory)


class DiscordGuildEmojiFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = DiscordGuildEmoji

    guild = factory.SubFactory(GuildFactory)
    emoji = factory.Sequence(lambda n: f"emoji{n}")


class GuildStaffMembershipFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildStaffMembership

    guild = factory.SubFactory(GuildFactory)
    member = factory.SubFactory(MemberFactory)
    role = GuildStaffMembership.Role.CO_LEAD

    class Params:
        # Pass ``custom=True`` for a free-text-title entry (override ``custom_title`` to set the text);
        # the default stays a preset role so existing callers are unaffected.
        custom = factory.Trait(role="", custom_title="Studio Technician")


class VotePreferenceFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = VotePreference
        # ``signed_up`` saves the linked Member itself; the VotePreference is never
        # mutated, so factory-boy's extraneous post-hook save is not needed.
        skip_postgeneration_save = True

    member = factory.SubFactory(MemberFactory)
    guild_1st = factory.SubFactory(GuildFactory)
    guild_2nd = factory.SubFactory(GuildFactory)
    guild_3rd = factory.SubFactory(GuildFactory)

    @factory.post_generation
    def signed_up(obj, create, extracted, **kwargs):  # noqa: N805
        """Ensure the voting member has a linked User by default.

        Votes in production only exist for signed-up members; the live-standings
        and snapshot queries now filter to those. Existing tests didn't create
        Users, so we auto-link one here unless ``signed_up=False`` is passed to
        exercise the exclusion path.
        """
        if not create or extracted is False or obj.member.user_id is not None:
            return
        with mute_signals(post_save):
            user = User.objects.create_user(username=f"voter_{obj.member.pk}")
        obj.member.user = user
        obj.member.save(update_fields=["user"])


class FundingSnapshotFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = FundingSnapshot

    cycle_label = factory.Sequence(lambda n: f"Month {n} 2026")
    contributor_count = 10
    funding_pool = Decimal("100.00")
    results = factory.LazyFunction(dict)


class AnnouncementDraftFactory(factory.django.DjangoModelFactory):
    """A composer announcement: a site draft by default, titled the way the composer titles it.

    Pass ``audience`` with ``guild`` or ``class_offering`` for a guild or class row (the title
    follows). Traits: ``sent`` (sent now), ``queued`` (queued for the background send now) and
    ``given_up`` (off the queue with its error kept: the Could not send state).
    """

    class Meta:
        model = AnnouncementDraft

    author = factory.SubFactory(UserFactory)
    audience = AnnouncementDraft.Audience.SITE
    guild = None
    class_offering = None
    funding_snapshot = None
    body = "<p>Factory announcement message.</p>"
    title = factory.LazyAttribute(
        lambda o: (
            AnnouncementDraft(
                audience=o.audience,
                guild=o.guild,
                class_offering=o.class_offering,
                funding_snapshot=o.funding_snapshot,
            ).announcement_category
        )
    )

    class Params:
        sent = factory.Trait(sent_at=factory.LazyFunction(timezone.now))
        queued = factory.Trait(send_requested_at=factory.LazyFunction(timezone.now))
        given_up = factory.Trait(send_error="Factory provider timed out.")


class GuildOrientationSettingsFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = GuildOrientationSettings
        django_get_or_create = ("guild",)

    guild = factory.SubFactory(GuildFactory)
    is_enabled = True


class OrientationTypeFactory(factory.django.DjangoModelFactory):
    """One orientation type per (owner, name) — reused, so an owner's slots share a type by default.

    ``equipment_owned=True`` flips the owner: ``guild=None`` plus a fresh Equipment
    (the exactly-one-owner constraint). ``equipment`` rides the get-or-create key so
    ``guild=None`` types don't collapse onto one row within a test.
    """

    class Meta:
        model = OrientationType
        django_get_or_create = ("guild", "equipment", "name")

    class Params:
        equipment_owned = factory.Trait(
            guild=None, equipment=factory.SubFactory("tests.membership.factories.EquipmentFactory")
        )

    guild = factory.SubFactory(GuildFactory)
    equipment = None
    name = "Orientation"
    duration_minutes = 60
    price_cents = 0
    default_seats = 4


class OrientationAvailabilityFactory(factory.django.DjangoModelFactory):
    """A guild-owned Tuesday 6 to 7 PM rule by default; ``equipment_owned=True`` for a carved equipment one.

    The equipment trait sets ``guild=None``, an equipment-owned type, and a 60 minute
    slot length (the equipment editor always sets one). The guild direction stays as
    it was: the type's guild derives from the rule's guild, so a guild row never
    silently gets ``None``.
    """

    class Meta:
        model = OrientationAvailability

    class Params:
        equipment_owned = factory.Trait(
            guild=None,
            orientation_type=factory.SubFactory(OrientationTypeFactory, equipment_owned=True),
            slot_minutes=60,
        )
        # An open row (#532): any time in the window, any orientation, one person's hours.
        open_window = factory.Trait(
            booking_style=OrientationAvailability.BookingStyle.OPEN,
            orientation_type=None,
            orienter=factory.SubFactory(MemberFactory),
        )

    guild = factory.SubFactory(GuildFactory)
    orientation_type = factory.SubFactory(OrientationTypeFactory, guild=factory.SelfAttribute("..guild"))
    weekday = OrientationAvailability.Weekday.TUESDAY
    start_time = factory.LazyFunction(lambda: time(18, 0))
    end_time = factory.LazyFunction(lambda: time(19, 0))
    seats = 4


class OrientationAvailabilityBlockFactory(factory.django.DjangoModelFactory):
    """A 3-hour availability window two days out, with enabled orientation settings by default."""

    class Meta:
        model = OrientationAvailabilityBlock
        skip_postgeneration_save = True

    guild = factory.SubFactory(GuildFactory)
    orienter = factory.SubFactory(MemberFactory)
    # A one off by default; generation sets availability, and a typed window sets orientation_type (#532).
    availability = None
    orientation_type = None
    # Minute-aligned like real blocks (the dashboard form posts half-hour times); the
    # picker's option values carry minute precision, so sub-minute starts can't round-trip.
    starts_at = factory.LazyFunction(lambda: (timezone.now() + timedelta(days=2)).replace(second=0, microsecond=0))
    # Derived from starts_at (not its own now()) so the span is exactly 3 hours.
    ends_at = factory.LazyAttribute(lambda o: o.starts_at + timedelta(hours=3))

    @factory.post_generation
    def enabled_settings(obj, create, extracted, **kwargs):  # noqa: N805
        """Give the block's guild enabled orientation settings so bookings work by default.

        Pass ``enabled_settings=False`` to skip (e.g. to exercise the disabled paths).
        """
        if not create or extracted is False:
            return
        GuildOrientationSettings.objects.get_or_create(guild=obj.guild, defaults={"is_enabled": True})

    @factory.post_generation
    def orienter_on_staff(obj, create, extracted, **kwargs):  # noqa: N805
        """Put the orientor on the guild's staff — carved-out slots are only bookable for leadership.

        Pass ``orienter_on_staff=False`` to skip (e.g. to exercise the departed-staffer path).
        """
        if not create or extracted is False:
            return
        if obj.guild.guild_lead_id != obj.orienter_id and not obj.guild.is_staffed_by(obj.orienter):
            GuildStaffMembership.objects.create(
                guild=obj.guild, member=obj.orienter, role=GuildStaffMembership.Role.ORIENTER
            )


class OrientationSlotFactory(factory.django.DjangoModelFactory):
    """A guild-owned bookable slot by default; ``equipment_owned=True`` for an equipment one.

    The equipment trait sets ``guild=None`` and an equipment-owned type (no
    settings row is created — equipment has no settings gate).
    """

    class Meta:
        model = OrientationSlot
        skip_postgeneration_save = True

    class Params:
        equipment_owned = factory.Trait(
            guild=None,
            orientation_type=factory.SubFactory(OrientationTypeFactory, equipment_owned=True),
        )

    guild = factory.SubFactory(GuildFactory)
    orientation_type = factory.SubFactory(OrientationTypeFactory, guild=factory.SelfAttribute("..guild"))
    starts_at = factory.LazyFunction(lambda: timezone.now() + timedelta(days=2))
    ends_at = factory.LazyFunction(lambda: timezone.now() + timedelta(days=2, hours=1))
    seats = 4

    @factory.post_generation
    def enabled_settings(obj, create, extracted, **kwargs):  # noqa: N805
        """Give the slot's guild enabled orientation settings so it's bookable by default.

        Pass ``enabled_settings=False`` to skip (e.g. to exercise the
        not-configured / disabled paths). No-op for equipment-owned slots
        (``guild`` is None — there is no settings row to create).
        """
        if not create or extracted is False or obj.guild is None:
            return
        GuildOrientationSettings.objects.get_or_create(guild=obj.guild, defaults={"is_enabled": True})


class OrientationBookingFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = OrientationBooking

    class Params:
        equipment_owned = factory.Trait(slot=factory.SubFactory(OrientationSlotFactory, equipment_owned=True))

    slot = factory.SubFactory(OrientationSlotFactory)
    member = factory.SubFactory(MemberFactory)
    # guild is denormalized from the slot in OrientationBooking.save() (None for equipment-owned).


class OrientationRecordFactory(factory.django.DjangoModelFactory):
    """An orientation an admin recorded by hand (issue #465), on a guild-owned type by default.

    Dated today. Pass ``orientation_type=OrientationTypeFactory(equipment_owned=True)``
    for an equipment-owned one; nothing else differs between the two.
    """

    class Meta:
        model = OrientationRecord

    member = factory.SubFactory(MemberFactory)
    orientation_type = factory.SubFactory(OrientationTypeFactory)
    completed_on = factory.LazyFunction(timezone.localdate)


class SkillCategoryFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SkillCategory
        django_get_or_create = ("name",)

    name = factory.Sequence(lambda n: f"Category {n}")
    slug = factory.Sequence(lambda n: f"category-{n}")


class SkillFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Skill
        django_get_or_create = ("name",)

    name = factory.Sequence(lambda n: f"Skill {n}")
    slug = factory.Sequence(lambda n: f"skill-{n}")
    category = factory.SubFactory(SkillCategoryFactory)
    status = Skill.Status.APPROVED


class MemberSkillFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = MemberSkill

    member = factory.SubFactory(MemberFactory)
    skill = factory.SubFactory(SkillFactory)


class LeaseFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = Lease
        exclude = ["tenant_obj"]

    tenant_obj = factory.SubFactory(MemberFactory)
    content_type = factory.LazyAttribute(lambda o: ContentType.objects.get_for_model(o.tenant_obj))
    object_id = factory.LazyAttribute(lambda o: o.tenant_obj.pk)
    space = factory.SubFactory(SpaceFactory)
    lease_type = Lease.LeaseType.MONTH_TO_MONTH
    base_price = Decimal("200.00")
    monthly_rent = Decimal("200.00")
    start_date = factory.LazyFunction(lambda: timezone.localdate() - timedelta(days=30))


class SlideshowZoneFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = SlideshowZone

    name = factory.Sequence(lambda n: f"Zone {n}")
    slug = factory.Sequence(lambda n: f"zone-{n}")
    is_enabled = True
    sort_order = factory.Sequence(lambda n: n)


class SlideshowSlideFactory(factory.django.DjangoModelFactory):
    """A custom slide by default. Use the ``announcement`` kind + ``announcement=`` for a mirror."""

    class Meta:
        model = SlideshowSlide

    kind = SlideshowSlide.Kind.CUSTOM
    title = factory.Sequence(lambda n: f"Slide {n}")
    is_enabled = True
    sort_order = factory.Sequence(lambda n: n)


def tiny_png_bytes() -> bytes:
    """A small but *complete* PNG.

    Built with Pillow rather than hand-rolled bytes so the image-normalizing save()
    path can actually decode it — a truncated stream would log a "broken data stream"
    warning on every floor-plan save in the suite.
    """
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (32, 32), (200, 120, 40)).save(buf, "PNG")
    return buf.getvalue()


class FloorplanFactory(factory.django.DjangoModelFactory):
    """A published floor with a real (tiny) image so the map renders in specs."""

    class Meta:
        model = Floorplan

    name = factory.Sequence(lambda n: f"Floor {n}")
    image = factory.LazyFunction(lambda: SimpleUploadedFile("floor.png", tiny_png_bytes(), content_type="image/png"))
    is_published = True
    sort_order = factory.Sequence(lambda n: n)


class MapHotspotFactory(factory.django.DjangoModelFactory):
    """A studio region bound to an available Space by default."""

    class Meta:
        model = MapHotspot

    floorplan = factory.SubFactory(FloorplanFactory)
    shape = MapHotspot.Shape.REGION
    kind = MapHotspot.Kind.STUDIO
    space = factory.SubFactory(SpaceFactory)
    x = Decimal("10.00")
    y = Decimal("10.00")
    w = Decimal("20.00")
    h = Decimal("15.00")


class SpaceRequestFactory(factory.django.DjangoModelFactory):
    """A pending studio-lease request. Pass ``kind=`` for a cubby ask."""

    class Meta:
        model = SpaceRequest

    requester = factory.SubFactory(MemberFactory)
    space = factory.SubFactory(SpaceFactory)
    kind = SpaceRequest.RequestKind.LEASE
    state = SpaceRequest.ModerationState.PENDING


class EquipmentFactory(factory.django.DjangoModelFactory):
    """A standalone active tool by default. Pass ``guild=`` / ``unlocking_orientations=[...]`` to gate it."""

    class Meta:
        model = Equipment
        skip_postgeneration_save = True

    name = factory.Sequence(lambda n: f"Equipment {n}")
    kind = Equipment.Kind.TOOL
    guild = None
    is_active = True

    @factory.post_generation
    def unlocking_orientations(  # noqa: N805
        obj: Equipment, create: bool, extracted: list[OrientationType] | None, **kwargs: object
    ) -> None:
        """Gate the item: completing any one of ``extracted`` unlocks it (#656)."""
        if create and extracted:
            obj.unlocking_orientations.set(extracted)


class EquipmentStaffMembershipFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = EquipmentStaffMembership

    equipment = factory.SubFactory(EquipmentFactory)
    member = factory.SubFactory(MemberFactory)
    role = EquipmentStaffMembership.Role.MANAGER


class EquipmentHoursFactory(factory.django.DjangoModelFactory):
    """A Tuesday 9 to 5 window by default."""

    class Meta:
        model = EquipmentHours

    equipment = factory.SubFactory(EquipmentFactory)
    weekday = EquipmentHours.Weekday.TUESDAY
    start_time = factory.LazyFunction(lambda: time(9, 0))
    end_time = factory.LazyFunction(lambda: time(17, 0))
    is_active = True


class EquipmentReservationFactory(factory.django.DjangoModelFactory):
    """A confirmed one-hour reservation two days out by default."""

    class Meta:
        model = EquipmentReservation

    equipment = factory.SubFactory(EquipmentFactory)
    member = factory.SubFactory(MemberFactory)
    starts_at = factory.LazyFunction(lambda: timezone.now() + timedelta(days=2))
    ends_at = factory.LazyAttribute(lambda o: o.starts_at + timedelta(hours=1))
    status = EquipmentReservation.Status.CONFIRMED


class WikiPageFactory(factory.django.DjangoModelFactory):
    """A space-wide Community how-to by default.

    Pass ``guild=`` to scope it, ``equipment=`` to link a tool (with ``kind=MACHINE``),
    and ``status=`` to move it up the ladder. The slug and QR code fill themselves.
    """

    class Meta:
        model = WikiPage

    title = factory.Sequence(lambda n: f"Wiki page {n}")
    kind = WikiPage.Kind.HOWTO
    body = "How this part of the space works."
    created_by = factory.SubFactory(MemberFactory)
    updated_by = factory.LazyAttribute(lambda o: o.created_by)
    # The factory page is member-written, so its body clock is stamped exactly as
    # ``create_page`` stamps an authored page. Blank means "still what the equipment seeder
    # wrote" — the reading page shows the invitation there rather than the prose, and the
    # seeder treats it as its own to overwrite. Use the ``seeded`` trait for that state.
    body_edited_at = factory.LazyFunction(timezone.now)

    class Params:
        # ``verified=True`` gives a green check dated now, by the page's own author;
        # override ``verified_by=`` when the spec cares who stood behind it.
        verified = factory.Trait(
            status=WikiPage.Status.GUILD_VERIFIED,
            verified_by=factory.SelfAttribute("created_by"),
            verified_at=factory.LazyFunction(timezone.now),
        )
        official = factory.Trait(status=WikiPage.Status.OFFICIAL)
        # A page exactly as the equipment seeder leaves it: authorless, body clock blank,
        # so it reads as a stub and the seeder still owns its content.
        seeded = factory.Trait(created_by=None, updated_by=None, body_edited_at=None)
        archived = factory.Trait(
            archived_at=factory.LazyFunction(timezone.now),
            archive_reason="Replaced by the new guide.",
        )


class WikiPageFactFactory(factory.django.DjangoModelFactory):
    class Meta:
        model = WikiPageFact

    page = factory.SubFactory(WikiPageFactory)
    label = factory.Sequence(lambda n: f"Fact {n}")
    value = factory.Sequence(lambda n: f"Answer {n}")


class WikiRevisionFactory(factory.django.DjangoModelFactory):
    """One saved version. Mirrors its page's current state unless overridden."""

    class Meta:
        model = WikiRevision

    page = factory.SubFactory(WikiPageFactory)
    title = factory.LazyAttribute(lambda o: o.page.title)
    body = factory.LazyAttribute(lambda o: o.page.body)
    status = factory.LazyAttribute(lambda o: o.page.status)
    author = factory.SubFactory(MemberFactory)


class WikiAttachmentFactory(factory.django.DjangoModelFactory):
    """A link attachment by default — the XOR constraint forbids setting both sides."""

    class Meta:
        model = WikiAttachment

    page = factory.SubFactory(WikiPageFactory)
    label = factory.Sequence(lambda n: f"Attachment {n}")
    url = "https://example.com/spec-sheet"
    uploaded_by = factory.SubFactory(MemberFactory)

    class Params:
        # ``as_file=True`` swaps the link for a small uploaded PDF, since one field
        # carries both and the constraint allows exactly one.
        as_file = factory.Trait(
            url="",
            file=factory.LazyFunction(
                lambda: SimpleUploadedFile("sheet.pdf", b"%PDF-1.4 test", content_type="application/pdf")
            ),
        )


class WikiDraftFactory(factory.django.DjangoModelFactory):
    """A draft against an existing page. Pass ``page=None`` for a not-yet-created page."""

    class Meta:
        model = WikiDraft

    page = factory.SubFactory(WikiPageFactory)
    author = factory.SubFactory(MemberFactory)
    kind = WikiPage.Kind.HOWTO
    title = "Half typed title"
    body = "<p>Half typed body.</p>"


class WikiReportFactory(factory.django.DjangoModelFactory):
    """An open report by default. Pass ``resolved=True`` for one somebody already closed."""

    class Meta:
        model = WikiReport

    page = factory.SubFactory(WikiPageFactory)
    reporter = factory.SubFactory(MemberFactory)
    reason = factory.Sequence(lambda n: f"Step {n} is backwards. You lower the guard after the fence.")

    class Params:
        resolved = factory.Trait(
            resolved_at=factory.LazyFunction(timezone.now),
            resolved_by=factory.SelfAttribute("reporter"),
            resolution="Fixed the sentence.",
        )


class WikiEditLockFactory(factory.django.DjangoModelFactory):
    """A live lock. Age ``refreshed_at`` with ``queryset.update`` to make it stale —
    the field is ``auto_now``, so a plain save would bump it right back."""

    class Meta:
        model = WikiEditLock

    page = factory.SubFactory(WikiPageFactory)
    holder = factory.SubFactory(MemberFactory)


class WikiWantedPageFactory(factory.django.DjangoModelFactory):
    """An open, unclaimed, space-wide request by default.

    Pass ``guild=`` to scope it, ``claimed_by=`` plus ``claimed_at=`` to put a name on it,
    and ``fulfilled_page=`` to close it. ``title_normalized`` fills itself in ``save()``.
    """

    class Meta:
        model = WikiWantedPage

    title = factory.Sequence(lambda n: f"Wanted page {n}")
    note = ""
    created_by = factory.SubFactory(MemberFactory)

    class Params:
        # A claim that has sat past the 30-day staleness window, so a lead's Release
        # control and the "claimed 5 weeks ago" line both have something to describe.
        stale_claim = factory.Trait(
            claimed_by=factory.SubFactory(MemberFactory),
            claimed_at=factory.LazyFunction(lambda: timezone.now() - timedelta(days=40)),
        )


class WikiSearchMissFactory(factory.django.DjangoModelFactory):
    """One member's zero-result search. ``query_normalized`` mirrors ``query``."""

    class Meta:
        model = WikiSearchMiss

    query = factory.Sequence(lambda n: f"missing thing {n}")
    query_normalized = factory.LazyAttribute(lambda o: normalize_wiki_ask(o.query))
    member = factory.SubFactory(MemberFactory)


_actor_numbers = itertools.count(1)


def acting_admin(*, with_member: bool = True) -> User:
    """An account that makes a permission change in a spec: the methods that log one require it (#1361).

    ``with_member=False`` is a superuser with no member record, which the grant email words as
    "An admin".
    """
    number = next(_actor_numbers)
    user = User.objects.create_user(username=f"acting-admin-{number}", email=f"acting-admin-{number}@example.com")
    if not with_member:
        Member.objects.filter(user=user).delete()
        user.refresh_from_db()
    return user
