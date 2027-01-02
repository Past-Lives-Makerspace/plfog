"""The guidance registry: what never changes about a feature between releases (#1007).

A changelog fragment says what a release changed and names the ``feature`` it belongs to; this
module holds the rest, once per feature key: a title, where the feature lives, the few steps a
member follows to use it, and the Guided Tour (:mod:`core.tours`) a release may point at; the
captioned screenshots a release walks through live on the fragment itself (#1050). What's New
reads it to offer "Open it", the New! badge and
the per feature button key on it, and the two CI scripts check a fragment's ``feature`` and
``guidance`` against it.

Keys are ``<area>.<slug>`` under :data:`core.help_registry.KEY_PATTERN`, like help keys and
tour targets, so one grammar covers every registry. ``guild`` covers ``guild.*`` when a
What's New button asks for a whole area.

Import-light on purpose: dataclasses and typing only, no Django at import, because
``.github/scripts/check_changelog_fragment.py`` and ``check_pr_description.py`` import it the
way they import :mod:`plfog.changelog`, with no settings. Anything that needs Django (URL
reversing, a member's guild) is imported inside the function that needs it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

if TYPE_CHECKING:
    from membership.models import Guild, Member


@dataclass(frozen=True)
class Guidance:
    """One feature as a member is taught it.

    ``url_name`` is where the feature lives; ``url_kwargs`` resolves the URL's arguments for one
    member (the :class:`core.tours.Tour` shape) and may raise ``ValueError`` when the member has
    nothing to open it on, in which case the caller hides the link. ``query`` lands on a page's
    tab, as the guild page reads ``?tab=``. ``steps`` are 2 to 5 plain lines, written for
    members (STANDARDS §13). ``tour`` is the Guided Tour a fragment may declare with
    ``guidance = "tour"``; ``help_key`` is the matching Info View key, when one exists. ``target`` (#1051) is the feature's main control, a key placed on it as
    ``data-guidance-target``, which Open <feature> rings on arrival when a fragment names none.

    Search (#1477) reads three more. ``audiences`` are the What's New audience keys
    (``plfog.changelog.AUDIENCES``) who may reach the feature, required so a new feature never
    lists for everyone by default; an admin is offered every feature. ``keywords`` are the other
    words someone might type for it ("training", "stop emails"), and ``summary`` the one line of
    what it does, which falls back to the first step. ``requires`` names the page's own gate, a key
    of :data:`core.search.GATES`, for a page some viewers reach by a permission no audience names
    (the Tours pages, Manage Events, Payments); when set, that gate alone decides who lists it.
    """

    key: str
    title: str
    url_name: str
    steps: tuple[str, ...]
    audiences: tuple[str, ...]
    url_kwargs: Callable[[Member], dict[str, Any]] | None = None
    query: dict[str, str] | None = None
    tour: str | None = None
    help_key: str | None = None
    target: str | None = None
    keywords: tuple[str, ...] = ()
    summary: str = ""
    requires: str = ""

    @property
    def where(self) -> str:
        """Where the feature lives as a person finds it: "Settings › Notifications", "Guild Page › Cubbies"."""
        place = PAGE_NAMES[self.url_name]
        return f"{place} › {' › '.join(TAB_NAMES[value] for value in self.query.values())}" if self.query else place

    @property
    def what(self) -> str:
        """The one line search shows under the title: the summary, else the first step."""
        return self.summary or self.steps[0]

    def url(self, kwargs: dict[str, Any]) -> str:
        """Where this feature lives, from ``url_kwargs`` already resolved for a member.

        Split from :func:`url_for` so a caller drawing many entries (What's New) can resolve a
        member's guild once per resolver and build each URL from it.
        """
        from django.urls import reverse

        url = reverse(self.url_name, kwargs=kwargs)
        return f"{url}?{urlencode(self.query)}" if self.query else url


#: What each page a feature lives on is called in the sidebar and on Admin Tools, for search's "where" line (#1477).
PAGE_NAMES = {
    "billing_admin_dashboard": "Payments and Reports",
    "billing_admin_reports": "Admin Tools › Reconciliation",
    "classes:admin_classes": "Admin Tools › All Classes",
    "classes:admin_discount_codes": "Admin Tools › Discount Codes",
    "classes:admin_overview": "Admin Tools › Classes",
    "classes:admin_registrations": "Admin Tools › Registrations",
    "classes:admin_settings": "Admin Tools › Class Settings",
    "classes:admin_teaching_page_settings": "Admin Tools › Teaching Page",
    "classes:public_class_detail": "Classes › A Class",
    "classes:public_list": "Classes",
    "classes:teach_class_create": "Teaching › New Class",
    "classes:teach_dashboard": "Teaching › My Classes",
    "classes:teach_class_detail": "Teaching › Your Class",
    "classes:teach_class_edit": "Teaching › Edit Class",
    "classes:teach_class_registrations": "Teaching › Your Class › Registrations",
    "classes:teach_class_waitlist": "Teaching › Your Class › Waitlist",
    "classes:teach_discount_codes": "Teaching › Discount Codes",
    "classes:teach_overview": "Teaching",
    "classes:teach_why": "Host a Class",
    "hours:my_hours": "My Hours",
    "hq:ledger": "HQ › PL Ledger",
    "hub_admin_checkout": "Admin Tools › Checkout",
    "hub_admin_cms": "Admin Tools › Manage CMS",
    "hub_admin_events": "Admin Tools › Events",
    "hub_admin_features": "Admin Tools › Manage Features",
    "hub_admin_guilds": "Admin Tools › Guilds",
    "hub_admin_member_agreement": "Admin Tools › Member Agreement",
    "hub_admin_members": "Admin Tools › Members",
    "hub_admin_memberships": "Admin Tools › Memberships",
    "hub_admin_site_settings": "Admin Tools › Site Settings",
    "hub_admin_slideshow": "Admin Tools › Slideshow",
    "hub_admin_spotlight": "Admin Tools › Spotlight",
    "hub_admin_tools": "Admin Tools",
    "hub_admin_voting_settings": "Admin Tools › Voting Settings",
    "hub_announcements": "Email Members",
    "hub_beta_feedback": "Feedback",
    "hub_admin_feedback_inbox": "Admin Tools › Feedback Inbox",
    "hub_community_calendar": "Calendar",
    "hub_event_review_queue": "Events Awaiting Review",
    "hub_compose": "Email Members",
    "hub_equipment_index": "Reservations",
    "hub_equipment_manage": "Reservations › Manage",
    "hub_guild_detail": "Guild Page",
    "hub_guild_edit": "Guild Settings",
    "hub_reserve": "Reserve or Create an Event",
    "hub_guild_orientations": "Guild Settings › Orientations",
    "hub_guild_voting": "Guild Voting",
    "hub_home": "Home",
    "hub_council_reminders": "Home › Council Reminders",
    "hub_manage_bookings": "Manage Bookings",
    "hub_member_directory": "Member Directory",
    "hub_orientation_discounts": "Orientations › Discounts",
    "hub_orientations": "Orientations",
    "hub_spaces": "Spaces",
    "hub_user_settings": "Settings",
    "hub_violation_register": "Admin Tools › Violation Register",
    "hub_wiki_home": "Member Wiki",
    "manage_activity": "Admin Tools › Activity Log",
    "polls:mine": "Polls",
    "social:submit": "Social Media › Submit Content",
    "social:inbox": "Social Media › Inbox",
    "social:settings": "Social Media › Settings",
    "sell:pieces": "Sell Your Work",
    "sell:new": "Sell Your Work › New Piece",
    "social:newsletter": "Social Media › Newsletter",
    "tours:calendar": "Tours › Calendar",
    "tours:cancelled": "Tours › Cancelled",
    "tours:give": "Give Tours",
    "tours:past": "Tours › Past",
    "tours:settings": "Tours › Settings",
    "tours:upcoming": "Tours",
}

#: What the tab a ``query`` value opens is called on its page.
TAB_NAMES = {
    "access": "Who Can Reserve",
    "account": "Account",
    "admin": "Admin",
    "announcements": "Email Members",
    "api": "API",
    "basic": "Basic Information",
    "bookings": "Bookings",
    "brand": "Brand",
    "calendar": "Calendar",
    "cubbies": "Cubbies",
    "discord": "Discord",
    "content": "FAQ",
    "emails": "Email Log",
    "event": "Create an Event",
    "events": "Events",
    "general": "General",
    "guilds": "Guilds",
    "images": "Images",
    "kiln": "Kiln Tickets",
    "links": "Links",
    "meeting_notes": "Meeting Notes",
    "meetings": "Meetings",
    "members": "Members",
    "mine": "My Home",
    "newmembers": "New Members",
    "notifications": "Notifications",
    "officers": "Guild Officers",
    "orientations": "Orientations",
    "payments": "Payments",
    "payouts": "Payouts",
    "polls": "Polls",
    "profile": "Profile",
    "reservations": "Reservations",
    "settings": "Settings",
    "staff": "Staff",
    "stripe": "Stripe",
    "teachers": "Teachers",
    "students": "My Past Students",
    "studio_hours": "Studio Hours",
    "welcome_email": "Welcome Email",
    "where": "Where and When",
    "wiki": "Wiki",
}


def _a_guild(member: Member, *, staffed_only: bool) -> Guild:
    """The guild a member's guild entries open: one they staff, else one they belong to, else,
    for an admin who can open every guild page, the first active one.

    ``staffed_only`` is for pages that need lead authority (the guild edit page), where a plain
    membership is not enough. Raises ``ValueError`` when there is no such guild.
    """
    from membership.models import Guild

    guild = member.staffed_guilds.order_by("name").first()
    if guild is None and not staffed_only:
        guild = Guild.objects.filter(memberships__member=member, is_active=True).order_by("name").first()
    if guild is None and member.is_fog_admin:
        guild = Guild.objects.filter(is_active=True).order_by("name").first()
    if guild is None:
        raise ValueError(f"Member {member.pk} has no guild to open this guidance on")
    return guild


def _review_queue(member: Member) -> dict[str, Any]:
    """Manage Classes admits fog admins and CMS Administrators only (``classes_review_access_required``).

    A guild lead or Class Reviewer reaches a class through its signed review link instead, so
    for them there is no page to open and the caller hides the link.
    """
    from membership.models import AdminCapability

    if member.is_fog_admin or member.has_admin_capability(AdminCapability.Capability.CLASS_APPROVER):
        return {}
    raise ValueError(f"Member {member.pk} cannot open Manage Classes; guild reviewers review from the email")


def _guild_slug(member: Member) -> dict[str, Any]:
    return {"slug": _a_guild(member, staffed_only=False).slug}


def _staffed_guild_pk(member: Member) -> dict[str, Any]:
    return {"pk": _a_guild(member, staffed_only=True).pk}


def _kiln_guild_slug(member: Member) -> dict[str, Any]:
    """The guild that runs the kiln, whichever guilds ``member`` is in: its page holds everyone's Kiln Tickets tab."""
    from django.conf import settings

    return {"slug": settings.KILN_GUILD_SLUG}


def _managed_item_slug(member: Member) -> dict[str, Any]:
    """An item ``member`` manages, a room or space first: where Who Can Reserve (#1952) opens.

    Raises ``ValueError`` when they manage none, so the entry is left out.
    """
    from membership.models import Equipment

    items = list(Equipment.objects.active().select_related("guild").order_by("name"))
    managed = member.manageable_equipment_ids(items)
    mine = sorted((item for item in items if item.pk in managed), key=lambda item: item.kind == Equipment.Kind.TOOL)
    if not mine:
        raise ValueError(f"Member {member.pk} manages no item")
    return {"slug": mine[0].slug}


def _may_make_events(member: Member) -> bool:
    """Whether the guide (#1952) offers ``member`` Create an event, by their own roles."""
    from core.models import SiteConfiguration
    from membership.models import AdminCapability

    Capability = AdminCapability.Capability
    return (
        member.is_fog_admin
        or member.staffed_guilds.exists()
        or member.has_admin_capability(Capability.EVENT_CREATOR)
        or member.has_admin_capability(Capability.EVENTS_APPROVER)
        or SiteConfiguration.load().member_event_policy != SiteConfiguration.MemberEventPolicy.DISABLED
    )


def _makes_events(member: Member) -> dict[str, Any]:
    """The guide (#1952) for somebody it offers Create an event; ``ValueError`` for anyone else, so the entry is left out."""
    if not _may_make_events(member):
        raise ValueError(f"Member {member.pk} may not create an event")
    return {}


def _uses_the_guide(member: Member) -> dict[str, Any]:
    """The guide (#1952) for somebody its button shows to: they may create an event or reserve a room.

    Raises ``ValueError`` for anyone else, so the entry is left out.
    """
    from membership.models import Equipment

    if _may_make_events(member):
        return {}
    rooms = list(Equipment.objects.active().exclude(kind=Equipment.Kind.TOOL).select_related("guild"))
    if member.status != member.Status.ACTIVE or not member.reservable_equipment_ids(rooms):
        raise ValueError(f"Member {member.pk} may neither create an event nor reserve a room")
    return {}


def _a_taught_class(member: Member) -> dict[str, Any]:
    """The newest class ``member`` teaches: where search opens a help key on one class's teaching pages (#1477).

    Raises ``ValueError`` when they teach none, so the entry is left out.
    """
    from classes.models import ClassOffering

    pk = ClassOffering.objects.for_instructor(member).order_by("-pk").values_list("pk", flat=True).first()
    if pk is None:
        raise ValueError(f"Member {member.pk} teaches no class")
    return {"pk": pk}


def _a_listed_class(member: Member) -> dict[str, Any]:
    """The newest class in the catalog: where search opens a help key on a class's public page (#1477).

    Any member may open one. Raises ``ValueError`` when the catalog is empty.
    """
    from classes.models import ClassOffering

    slug = ClassOffering.objects.public().order_by("-pk").values_list("slug", flat=True).first()
    if slug is None:
        raise ValueError("No class is listed")
    return {"slug": slug}


def _guild_tab(
    key: str, audiences: tuple[str, ...], title: str, tab: str, steps: tuple[str, ...], **extra: Any
) -> Guidance:
    """A feature that is one tab of the guild page."""
    return Guidance(
        key=key,
        audiences=audiences,
        title=title,
        url_name="hub_guild_detail",
        url_kwargs=_guild_slug,
        query={"tab": tab},
        steps=steps,
        **extra,
    )


_GUIDANCE_LIST = (
    # Home
    # What's New itself ships in part 2 of #1007, on this same stack; registered now so part 2's fragment can name it.
    Guidance(
        key="home.whats-new",
        audiences=("members",),
        title="What's New",
        keywords=(
            "updates",
            "changelog",
            "release notes",
            "new features",
            "news",
        ),
        summary="See what changed in the portal lately, by role.",
        url_name="hub_home",
        steps=(
            "On Home, press What's New in the header.",
            "Pick the tab for your role: For Members, For Instructors, For Guild Staff or For Admins.",
            "Press Open it on an entry to go to that feature.",
        ),
    ),
    # Home's Admin tab (#1360): the dashboard admins land on, a tab of Home rather than a page of its own.
    Guidance(
        key="home.admin",
        audiences=("admins",),
        title="Admin Dashboard",
        keywords=(
            "dashboard",
            "stats",
            "overview",
            "health",
            "csv",
        ),
        summary="The admin dashboard: tiles and cards for the period you pick.",
        url_name="hub_home",
        query={"tab": "admin"},
        steps=(
            "On Home, the Admin tab opens first for admins; My Home is one tab over.",
            "Pick Last 7 Days, Last 30 Days, Last 90 Days or Custom to change the period the tiles and cards cover.",
            "Read Permission Changes, System Health, New Members and Latest Activity, or press Download CSV to save it all.",
        ),
    ),
    # Home's Guild Officers tab (#1359): council notes and officer shortcuts, a tab of Home.
    Guidance(
        key="home.officers",
        audiences=("guild-staff",),
        title="Guild Officers",
        keywords=(
            "council",
            "meeting notes",
            "officers",
            "leads",
            "minutes",
        ),
        summary="Council meeting notes and shortcuts for guild officers.",
        url_name="hub_home",
        query={"tab": "officers"},
        steps=(
            "On Home, the Guild Officers tab opens first for guild leads and staff; My Home is one tab over.",
            "See the next council meeting and press Add to my calendar.",
            "Read the Council Meeting Notes, or press + Add Notes to post them; every officer hears about new notes.",
        ),
    ),
    # Council Reminders (#1737): the reminders before every Council Meeting, for the Council Secretary and admins.
    Guidance(
        key="home.council-reminders",
        audiences=("admins",),
        requires="council-secretary",
        title="Council Reminders",
        keywords=("council", "council meeting", "reminder", "leadership-general", "secretary"),
        summary="Choose when Council Meeting reminders go out on Discord and by email.",
        url_name="hub_council_reminders",
        target="home.council-reminders",
        steps=(
            "On Home's Guild Officers tab, press Reminders under the next Council Meeting.",
            "Press + Add Reminder, pick Discord or Email, how many days before (0 is the day of) and the time.",
            "Each reminder goes out once before every council meeting. Use the ... menu to edit or delete one.",
        ),
    ),
    Guidance(
        key="home.door-code",
        audiences=("members",),
        keywords=("entrance", "lock", "keypad", "front door", "pin"),
        summary="Tap to reveal the front door code.",
        title="Door Code",
        url_name="hub_home",
        steps=(
            "On Home, find the Door Code box beside the title on a wide screen, or the card under the quick links.",
            "Press Tap to reveal to see the code, and Tap to hide to mask it again.",
        ),
    ),
    # Top bar search (#1477): the magnifier left of the bell on every hub page.
    Guidance(
        key="home.search",
        audiences=("members",),
        title="Search",
        url_name="hub_home",
        target="home.search",
        keywords=("find", "look up", "where is", "shortcut", "ctrl k"),
        summary="Find any page, tab or setting by typing a word or two.",
        steps=(
            "Press Search in the top bar, or press Ctrl+K (Cmd+K on a Mac) or / on any page.",
            "Type what you are looking for. A rough word works, even with a typo.",
            "Pick a result. It opens the page and tab and rings the setting.",
        ),
    ),
    Guidance(
        key="home.upcoming",
        audiences=("members",),
        title="Upcoming on Home",
        keywords=(
            "coming up",
            "schedule",
            "next",
            "events",
            "carousel",
        ),
        summary="Classes, events, meetings and your orientations coming up.",
        url_name="hub_home",
        steps=(
            "On Home, the Upcoming card rotates through classes, events, guild meetings, studio hours and your orientations.",
            "Use the arrows or the dots to move, and the pause button to hold it. A pause lasts until you press play or log out.",
            "Press Flyer on an event or class without a photo to open its printable flyer.",
        ),
    ),
    Guidance(
        key="home.spotlight",
        audiences=("members",),
        title="Spotlight Messages",
        keywords=(
            "ticker",
            "notices",
            "banner",
            "announcements",
            "news",
        ),
        summary="Short notices that crawl across the top of Home.",
        url_name="hub_home",
        steps=(
            "Spotlight messages crawl across one line at the top of Home. Hover to hold them still and click a link.",
            "Tap a message, or Read at the end of the line, to open it in full. Show less closes it.",
            "Press the X to hide the line until a new message arrives.",
            "Admins write them in Admin Tools under Spotlight, with start and end dates and a crawl speed slider.",
        ),
    ),
    Guidance(
        key="home.polls",
        audiences=("members",),
        title="Polls",
        keywords=(
            "vote",
            "survey",
            "poll results",
            "past polls",
        ),
        summary="Vote in an open poll and see past results.",
        url_name="hub_home",
        steps=(
            "While a poll is open, Home shows a Poll card near the bottom. Tap an answer to vote; the results show right away.",
            "Hide folds the card to one line once you have voted, and Show opens it again.",
            "See Past Polls under the poll lists every closed poll with its results and your answer.",
            "Admins post and close polls from Admin Tools under Polls.",
        ),
    ),
    Guidance(
        key="home.email-polls",
        audiences=("members",),
        title="Polls Sent to You",
        keywords=(
            "survey",
            "questions",
            "answer",
            "vote",
            "questionnaire",
        ),
        summary="Answer the polls sent to you and see their results.",
        url_name="polls:mine",
        steps=(
            "A poll someone sends you from Email Members shows under Needs Attention on Home, and comes by email.",
            "Tap Answer, pick your answers and press Send Answers. You can change them until the poll closes.",
            "Once you answer, the poll shows everyone's results.",
            "The Polls page lists every poll sent to you, open or closed.",
            "Senders: in Email Members choose Poll, write up to 10 questions and pick who gets it. The Polls tab shows how many answered.",
        ),
    ),
    Guidance(
        key="home.discord-reconnect",
        audiences=("members",),
        title="Reconnect Discord",
        keywords=(
            "discord",
            "server",
            "rejoin",
            "roles",
            "chat",
        ),
        summary="Get back on the Past Lives Discord server with your roles.",
        url_name="hub_home",
        target="home.discord-reconnect",
        steps=(
            "If your Discord is linked but you're not on the Past Lives server, Home shows Reconnect Discord under Needs Attention, and we email you too.",
            "Tap Reconnect Discord and approve on Discord. We add you to the server with your roles.",
            "Rather not? Tap Dismiss and it goes away.",
        ),
    ),
    Guidance(
        key="home.tour-hours",
        audiences=("members",),
        title="Set Your Tour Hours from Home",
        keywords=(
            "tour guide",
            "availability",
            "tour times",
            "schedule",
        ),
        summary="Set the hours visitors can book a tour with you.",
        url_name="hub_home",
        target="home.tour-hours",
        steps=(
            "If you're a Tour Guide with no tour hours yet, Home shows Set Your Tour Hours under Needs Attention.",
            "Tap Set Your Hours. My Hours opens at Every Week; set your hours there, or pick dates under Available On.",
            "Once your hours are saved, visitors can book you and the row goes away.",
        ),
    ),
    Guidance(
        key="home.orientation-requests",
        audiences=("members",),
        keywords=("training", "sign off", "checkout", "certification", "respond", "confirm", "decline"),
        summary="Orientation requests waiting for you to confirm or decline.",
        title="Orientation Requests on Home",
        url_name="hub_home",
        steps=(
            "An orientation request sent to you shows on Home under Needs Attention. Tap Respond to confirm or decline it.",
            "Guild and equipment staff see the other requests in their guilds under Guild Activity. The ? names who was asked; you don't need to act.",
            "A request nobody has answered by 8 AM is a line in the guild lead's and Co-Leads' morning staff email.",
            "A new Orientor or equipment manager is sent the requests already waiting.",
        ),
    ),
    Guidance(
        key="home.your-guilds",
        audiences=("members",),
        title="Your Guilds",
        keywords=(
            "join guild",
            "leave guild",
            "follow",
            "my guilds",
        ),
        summary="Join or leave guilds right from Home.",
        url_name="hub_home",
        target="home.guilds-edit",
        steps=(
            "On Home, press Edit beside Your Guilds.",
            "Switch a guild on to join it, or off to leave. Each change saves right away.",
            "Press Done. Your Guilds shows the guilds you are in.",
        ),
    ),
    Guidance(
        key="home.tour",
        audiences=("members",),
        title="Take the Tour",
        keywords=(
            "guided tour",
            "walkthrough",
            "intro",
            "getting started",
            "show me around",
        ),
        summary="A guided walk through the portal for new members.",
        url_name="hub_home",
        tour="member-welcome",
        steps=(
            "New members see a Take the tour banner at the top of Home. Press Take the tour to start, or close it to skip.",
            "Take the tour again any time from the Guided Tours card on the Help page.",
        ),
    ),
    # Guilds
    Guidance(
        key="guild.page",
        audiences=("members",),
        title="Your Guild Page",
        keywords=(
            "guild",
            "overview",
            "announcements",
            "group",
        ),
        summary="Your guild's announcements, meetings and tabs in one place.",
        url_name="hub_guild_detail",
        url_kwargs=_guild_slug,
        help_key="guild.join-leave",
        steps=(
            "Open Guilds in the sidebar and pick your guild.",
            "The Overview shows the guild's latest announcement, its Next Meeting card and its location lights.",
            "The tabs along the top hold the rest: Guild Calendar, Orientations, Meetings, Cubbies, Wiki and Polls, where the guild has them.",
        ),
    ),
    # Share and Invite (#1137): the guild page's hero actions.
    Guidance(
        key="guild.share",
        audiences=("members",),
        title="Share a Guild",
        keywords=(
            "share",
            "link",
            "copy link",
            "text",
            "send",
        ),
        summary="Send someone a link to a guild's page.",
        url_name="hub_guild_detail",
        url_kwargs=_guild_slug,
        target="guild.share",
        steps=(
            "Open a guild's page and press Share beside the Join button.",
            "On a phone or in the app, pick where to send the guild's link. Elsewhere, pick Copy link, Text or Email.",
            "The link opens the guild's page; whoever opens it signs in first.",
        ),
    ),
    Guidance(
        key="guild.invite",
        audiences=("guild-staff",),
        title="Invite Members to a Guild",
        keywords=(
            "invite",
            "add members",
            "recruit",
            "join",
        ),
        summary="Invite members to join your guild.",
        url_name="hub_guild_detail",
        url_kwargs=_guild_slug,
        target="guild.invite",
        steps=(
            "Guild leads, guild staff and admins: open your guild's page and press Invite.",
            "Type a name or email to find members, tick the ones to invite and press Send Invites.",
            "Each one gets a notice and an email. They join when they tap Join on the guild page.",
        ),
    ),
    _guild_tab(
        "guild.cubbies",
        ("members",),
        "Guild Cubbies",
        "cubbies",
        (
            "Open your guild's page and press the Cubbies tab.",
            "Tap an open cubby to rent it: pick what you pay each month, at or above the guild's minimum.",
            "Your Cubby shows your next charge and lets you change your amount, update your card or cancel.",
            "When every cubby is taken, press Notify Me When One Opens to join the waitlist.",
        ),
        keywords=(
            "storage",
            "shelf",
            "locker",
            "rent",
            "cubby",
            "waitlist",
        ),
        summary="Rent a cubby from your guild and manage your rental.",
    ),
    # The guild page's Members tab (#1723): every follower, when they joined and what they are oriented on.
    _guild_tab(
        "guild.members",
        ("guild-staff",),
        "Guild Members",
        "members",
        (
            "Guild leads, guild staff and admins: open your guild's page and press the Members tab.",
            "Each row shows who follows the guild, when and how they joined, whether Discord is linked and what they are oriented on.",
            "Press Oriented or Not Oriented to see only those members; the ... menu emails one.",
        ),
        keywords=(
            "members",
            "followers",
            "roster",
            "oriented",
            "orientation",
        ),
        summary="See who follows your guild and who is oriented.",
    ),
    # Fines (#1676): Fine Member in the Members tab's Actions menu; the same option is on the Member Directory.
    _guild_tab(
        "guild.fines",
        ("guild-staff",),
        "Fine a Member",
        "members",
        (
            "Guild leads, Co-Leads, Secretaries, Treasurers and admins: open your guild's page and press the Members tab.",
            "Press the ... menu on the member's row, then Fine Member. The same option is on the Member Directory.",
            "Say what happened and pick a tier. The form works out the amount.",
            "Press Send the Notice. The member gets it by email and has 48 hours to contest it.",
            "If they don't contest it, they get an invoice by email and pay by card. The source of authority can press Let Them Work It Off on the fine's page instead.",
        ),
        target="guild.members-actions",
        keywords=("fine", "penalty", "violation", "damage", "sawstop", "dumpster", "broke a rule"),
        summary="Fine a member who broke a rule or damaged something in your guild's space.",
    ),
    # Kiln Tickets (#691): the kiln guild's Kiln Tickets tab; a ticket's photos open full screen (#1364).
    Guidance(
        key="guild.kiln-tickets",
        audiences=("members",),
        title="Kiln Tickets",
        keywords=(
            "kiln",
            "firing",
            "ceramics",
            "pottery",
            "glaze",
            "bisque",
        ),
        summary="File a ticket for each piece you want fired.",
        url_name="hub_guild_detail",
        url_kwargs=_kiln_guild_slug,
        query={"tab": "kiln"},
        steps=(
            "Open the Ceramics Guild's page and press the Kiln Tickets tab.",
            "Press New ticket for each piece or set of matching pieces, add its photos and answer the questions.",
            "Tap a ticket's photo to see it full screen, with arrows through its other photos.",
        ),
    ),
    Guidance(
        key="guild.voting",
        audiences=("members",),
        title="Guild Voting",
        keywords=(
            "vote",
            "ballot",
            "funding",
            "rank",
            "top 3",
        ),
        summary="Rank the guilds you want funded each month.",
        url_name="hub_guild_voting",
        help_key="voting.rank-guilds",
        steps=(
            "Open Guild Voting in the sidebar.",
            "Rank your 1st, 2nd and 3rd choice guilds. Your ballot sticks and counts every month until you change it.",
        ),
    ),
    _guild_tab(
        "guild.orientations",
        ("members",),
        "Orientations",
        "orientations",
        (
            "Open your guild's page and press the Orientations tab.",
            "Pick an open time to book. Your booking has a conversation for questions and photos, and your Orientor replies there.",
            "If a time no longer works for the Orientor, they move your booking or ask you first. Your payment stays with the booking.",
        ),
        help_key="orientation.book-slot",
        keywords=("training", "sign off", "checkout", "certification", "book"),
        summary="Book an orientation to get signed off on a guild's space and tools.",
    ),
    Guidance(
        key="orientations.bookings",
        audiences=("guild-staff", "equipment-managers"),
        keywords=("training", "sign off", "checkout", "certification", "record", "bill", "visitor", "guest"),
        summary="Every booking for the orientations you run, and Record Orientation for one done by hand.",
        title="Orientation Bookings",
        url_name="hub_orientations",
        query={"view": "bookings"},
        steps=(
            "Open Orientations and press the Bookings tab to see every booking for the orientations you run.",
            "Press Add Member to put someone on a time. Pick Someone New for a visitor, and type their name and email.",
            "Press Record Orientation for one that happened outside the app. Tick Send a bill to email the member a bill they pay online.",
            "A billed orientation shows under Past with Unpaid or Paid beside it.",
        ),
        target="orientations.record",
    ),
    # The discounts report (#1856): a page of its own, on the Discounts tab.
    Guidance(
        key="orientations.discounts",
        audiences=("guild-staff", "equipment-managers", "admins"),
        keywords=("report", "sliding scale", "percent off", "first orientation", "bill", "csv"),
        summary="Every discount given on the orientations you run, with totals by guild and month.",
        title="Orientation Discounts",
        url_name="hub_orientation_discounts",
        steps=(
            "Open Orientations and press the Discounts tab.",
            "Pick a month, or press Dates for a range. Then narrow it to one discount type, or one guild if you run several.",
            "Every booking is listed with the regular price, what was paid and the discount.",
            "Press Download CSV or Print / Save as PDF to take the same report with you.",
        ),
        target="orientations.discounts",
    ),
    # Orientation hours (#430): every week, every few weeks, or by the month. Set on My Hours since #1300.
    Guidance(
        key="orientations.hours",
        audiences=("guild-staff", "equipment-managers"),
        keywords=("training", "sign off", "checkout", "certification", "availability", "schedule"),
        summary="Set when members can book the orientations you run.",
        title="Orientation Hours",
        url_name="hub_manage_bookings",
        steps=(
            "Open Manage Bookings and press Edit Hours beside a guild or a piece of equipment under Your Hours. It opens My Hours.",
            "Under Every Week, pick how often the hours repeat under Repeats: every week, every 2, 3 or 4 weeks, or by the month.",
            "Pick the first day under Starting on. A monthly set keeps that day's place in the month, or turn on Last of the month.",
            "Tick your orientations under Open To. Every change saves as you make it.",
        ),
        target="orientations.edit-hours",
    ),
    _guild_tab(
        "guild.reservations",
        ("members",),
        "Equipment Reservations",
        "reservations",
        (
            "Open your guild's page and press the Reservations tab, or Reservations in the sidebar.",
            "Pick a piece of equipment and a time to reserve it. Any orientation it needs is listed on its page.",
            "Each reservation has a conversation with the equipment managers. A New message tag marks a reply you have not read.",
        ),
        keywords=(
            "reserve",
            "book equipment",
            "machine",
            "tools",
            "schedule",
        ),
        summary="Reserve a piece of guild equipment for a time.",
    ),
    # The guide (#1952): one page to reserve a room, open a tool or create an event.
    Guidance(
        key="calendar.reserve-guide",
        audiences=("members", "guild-staff", "admins"),
        title="Reserve or Create an Event",
        keywords=("book a room", "room", "space", "hold", "add event", "new event", "propose an event", "meeting"),
        summary="Reserve a room for a time, or create an event, in one place.",
        url_name="hub_reserve",
        url_kwargs=_uses_the_guide,
        steps=(
            "Press Reserve or Create an Event on the Calendar, Reservations or your guild's page.",
            "Pick what you would like to do, then the room, the date and the time. You see what else is there that day.",
            "For an event, add its details. Nothing is saved until you press the button on Review.",
            "A reservation shows on the Calendar with what it is for. Members are not notified.",
            "Want people to come after all? Press Make It an Event on a room you reserved. Its room and time are kept.",
        ),
    ),
    # Rooms and who can reserve them (#1952): the item manage page's Who Can Reserve tab.
    Guidance(
        key="reservations.who-can-reserve",
        audiences=("guild-staff", "equipment-managers", "admins"),
        title="Who Can Reserve",
        keywords=("room", "space", "location", "access", "approved members", "common area", "permission"),
        summary="Choose who can reserve a room, space or tool you manage.",
        url_name="hub_equipment_manage",
        url_kwargs=_managed_item_slug,
        query={"tab": "access"},
        steps=(
            "Open a room, space or tool you manage from Reservations, press Manage, then the Who Can Reserve tab.",
            "Pick its own guild's lead and staff, all guild leads and staff and approved members, or every member. Press Save.",
            "For a room that is a whole Location, turn on Reserves the whole location on the Details tab.",
            "The guild picked in Site Settings, and admins, add and remove approved members under that setting.",
        ),
        target="reservations.who-can-reserve",
    ),
    # Sessions (#1096): Start and Stop on a machine reservation. The Bookings tab carries the member's button.
    Guidance(
        key="guild.machine-sessions",
        audiences=("members",),
        title="Machine Sessions",
        keywords=(
            "start session",
            "stop session",
            "credit",
            "qr",
            "machine time",
        ),
        summary="Start and stop a session on a machine you reserved.",
        url_name="hub_equipment_index",
        query={"view": "bookings"},
        steps=(
            "On a machine with Sessions turned on, scan its Start Your Session QR code, or open the Bookings tab under Reservations.",
            "During your reservation, press Start Session. Press Stop Session when you are done.",
            "The time you did not use, rounded up to the half hour, becomes credit on that machine for your next booking.",
        ),
        target="reservations.start-session",
    ),
    _guild_tab(
        "guild.wiki",
        ("members",),
        "Guild Wiki",
        "wiki",
        (
            "Open your guild's page and press the Wiki tab for the guild's own pages.",
            "Press Edit on a page to write. Print, History and the guild tools are in its More menu.",
            "Press Browse the Guild Wiki to open the guild's wiki as a page of its own, with its own search.",
        ),
        keywords=(
            "docs",
            "manual",
            "pages",
            "files",
            "knowledge",
        ),
        summary="Your guild's own wiki pages and files.",
    ),
    _guild_tab(
        "guild.meetings",
        ("members",),
        "Guild Meetings",
        "meetings",
        (
            "Open your guild's page and press the Meetings tab.",
            "Meeting notes, files and links show newest meeting first.",
            "Guild leads post notes from the guild's edit page. Edit notes on the tab takes them there.",
        ),
        help_key="guild.meeting-notes",
        keywords=(
            "minutes",
            "meeting notes",
            "agenda",
            "files",
        ),
        summary="Notes, files and links from your guild's meetings.",
    ),
    _guild_tab(
        "guild.polls",
        ("members",),
        "Guild Polls",
        "polls",
        (
            "Open your guild's page and press the Polls tab. It shows once the guild has a poll.",
            "Press Answer on an open poll. Once you have answered, View Results shows the answers so far.",
            "Guild leads, staff and admins press New Poll on the tab, or beside Email Members on the guild page. "
            "It opens the poll composer for your guild, and the tab shows how many have answered.",
        ),
        keywords=(
            "vote",
            "survey",
            "guild poll",
            "new poll",
            "results",
        ),
        summary="Answer your guild's polls, and send one if you lead it.",
    ),
    Guidance(
        key="guild.email-polls",
        audiences=("guild-staff",),
        title="Send a Poll to Your Guild",
        keywords=(
            "survey",
            "questions",
            "poll",
            "email",
            "send",
        ),
        summary="Send a poll to your guild by email.",
        url_name="hub_guild_edit",
        url_kwargs=_staffed_guild_pk,
        query={"tab": "announcements"},
        target="guild.email-polls",
        steps=(
            "Guild leads and staff: open your guild's settings and press the Email Members tab.",
            "Press New Poll. The composer opens on Poll with your guild chosen.",
            "Write up to 10 questions. A pick question can end with a write-in option, and Public results lets every member see the totals.",
            "The Polls tab in Email Members shows how many answered. When the poll closes, a results email waits in Drafts for you to finish.",
        ),
    ),
    Guidance(
        key="guild.orientation-settings",
        audiences=("guild-staff",),
        keywords=("training", "sign off", "checkout", "certification", "price", "booking note"),
        summary="Set the name, length, price and booking note of your guild's orientations.",
        title="Orientation Settings",
        url_name="hub_guild_orientations",
        url_kwargs=_staffed_guild_pk,
        help_key="guild.run-orientations",
        steps=(
            "Guild leads and staff: open your guild's settings and press the Orientations tab.",
            "Press Edit on an orientation to change its name, description, length, price and Booking note.",
            "The Booking note goes in the email a member gets when their orientation is confirmed. Links work there.",
            "To make a member's first orientation cheaper, put a percent in First orientation discount, beside the price.",
        ),
    ),
    Guidance(
        key="guild.staff",
        audiences=("guild-staff",),
        title="Guild Staff",
        keywords=(
            "co-lead",
            "officers",
            "roles",
            "orientor",
            "treasurer",
            "secretary",
        ),
        summary="Add co-leads, secretaries, treasurers and Orientors.",
        url_name="hub_guild_edit",
        url_kwargs=_staffed_guild_pk,
        query={"tab": "staff"},
        help_key="guild.manage-staff",
        tour="guild-lead",
        steps=(
            "Open your guild's edit page and press the Staff tab.",
            "Add co-leads, secretaries, treasurers and Orientors. Every staff role carries lead authority.",
            "Switch Class Reviewer on for the staff who review the guild's classes. Review requests go only to the lead and those reviewers.",
            "Drag a row by its grip, or use the arrows on a phone, to set the order the guild page's Guild Staff card shows.",
            "Press + Add a section to add a heading named however you like, then drag it into place. Its pencil renames it and its X removes it.",
        ),
    ),
    # Only approved teachers (#1677): a guild decides who may file classes under it.
    Guidance(
        key="guild.class-posts",
        audiences=("guild-staff",),
        title="Instagram Posts for Your Classes",
        keywords=("instagram", "social media", "class posts", "automatic posts", "turn off posts"),
        summary="Choose whether the portal makes Instagram posts for your guild's classes.",
        url_name="hub_guild_edit",
        url_kwargs=_staffed_guild_pk,
        query={"tab": "basic"},
        target="guild.class-posts",
        steps=(
            "Open your guild's settings and stay on the Basic Information tab.",
            "Turn off Make Instagram posts for this guild's classes to stop new ones. Posts already made stay.",
        ),
    ),
    Guidance(
        key="guild.teachers",
        audiences=("guild-staff",),
        title="Guild Teachers",
        keywords=("teach", "instructor", "approved", "class", "who can teach"),
        summary="Choose who may file classes for your guild.",
        url_name="hub_guild_edit",
        url_kwargs=_staffed_guild_pk,
        query={"tab": "teachers"},
        steps=(
            "Open your guild's settings and press the Teachers tab.",
            "Turn on Only approved teachers can teach for this guild, and change the message if you like.",
            "Pick a member under Approved Teachers and press Add Teacher. The guild lead and staff can always teach.",
            "Anyone else who presses Teach a Class on the guild page sees your message instead of the class form.",
        ),
    ),
    # Skipped dates of a repeating event (#1760), on the event composer the Events tab opens.
    Guidance(
        key="guild.events",
        audiences=("guild-staff",),
        title="Guild Events",
        keywords=("events", "meeting", "repeating", "skip a date", "holiday", "cancel a date"),
        summary="Add and edit your guild's events, and skip dates of a repeating one.",
        url_name="hub_guild_edit",
        url_kwargs=_staffed_guild_pk,
        query={"tab": "events"},
        steps=(
            "Guild leads and staff: open your guild's settings, press the Events tab and edit a repeating event.",
            "The Skipped Dates card lists its next dates. Press Skip beside one that can't happen, such as a holiday.",
            "Skip a Stretch takes a first and a last date and skips every date between them.",
            "A skipped date reads Skipped. Press Restore to bring it back. Skip and Restore save right away and tell nobody.",
        ),
    ),
    Guidance(
        key="wiki.home",
        audiences=("members",),
        title="Member Wiki",
        summary="The member wiki: every guild's pages and files.",
        url_name="hub_wiki_home",
        help_key="nav.wiki",
        keywords=("pdf", "document", "file", "photo", "upload"),
        steps=(
            "Open Member Wiki in the sidebar.",
            "Press a guild's card under Guild Wikis to open its pages and files. The space wide card comes first, then your guilds.",
            "Press Upload A File to put a PDF, a photo or a document on the wiki. The title fills in from the file name, you pick where it belongs, and it becomes a page of its own.",
            "Pages Waiting For You lists pages with their sections ready and nothing written yet. Tap one to start writing.",
            "In the editor, the Panel menu adds Info, Tip, Warning and Danger boxes. There are buttons for a checklist, a settings box and a divider too.",
        ),
    ),
    Guidance(
        key="calendar.events",
        audiences=("members",),
        title="Calendar",
        keywords=(
            "events",
            "rsvp",
            "schedule",
            "what's on",
            "happenings",
        ),
        summary="Every event at Past Lives, with RSVPs.",
        url_name="hub_community_calendar",
        help_key="calendar.filter",
        steps=(
            "Open Calendar in the sidebar.",
            "Every event has its own page with the photo, the date, the place, Get directions and how many people are going.",
            "RSVP with one tap and say how many you are bringing. Anyone can RSVP with a name and an email.",
        ),
    ),
    # The clash check under Location (#1952), on the event and class forms; it opens the guide's second step.
    Guidance(
        key="calendar.taken-locations",
        audiences=("instructors", "guild-staff"),
        title="Taken Locations",
        keywords=("location", "room", "clash", "conflict", "double booked", "overlap"),
        summary="See what else is in a Location before you put a class or an event there.",
        url_name="hub_reserve",
        query={"what": "event", "step": "where"},
        url_kwargs=_makes_events,
        steps=(
            "Pick a Location and a time on an event or a class. What else is there then shows right under it.",
            "Red means it is taken. Pick another time or Location. A class still saves as a draft.",
            "Yellow means what is there is open to others, so you can go ahead and share the space.",
        ),
        target="calendar.event-location",
    ),
    # Classes
    Guidance(
        key="classes.catalog",
        audiences=("members",),
        title="Classes",
        keywords=(
            "courses",
            "workshops",
            "book a class",
            "sign up",
            "learn",
        ),
        summary="Browse and book every class you can take.",
        url_name="classes:public_list",
        help_key="class.register",
        steps=(
            "Open Classes in the sidebar to browse every class you can book.",
            "A class with several dates lists them all on its page under Upcoming Dates.",
            "Press Register beside the date that works for you.",
        ),
    ),
    Guidance(
        key="classes.teach",
        audiences=("instructors",),
        title="Teaching",
        keywords=(
            "instructor",
            "my classes",
            "host",
            "class builder",
            "draft",
        ),
        summary="The classes you host, and the builder to write one.",
        url_name="classes:teach_overview",
        help_key="teach.create-class",
        tour="instructor",
        steps=(
            "Open Teaching in the sidebar to see the classes you host.",
            "Write a class in the builder, step by step. On a phone the steps are one button showing where you are.",
            "Submit it for review. The conversation on the class page is where you and the reviewers talk, with photos.",
            "Press Remind lead while it waits, Duplicate to run it again, or Delete a draft from the editor.",
        ),
    ),
    Guidance(
        key="classes.host",
        audiences=("members",),
        title="Host a Class",
        keywords=(
            "teach",
            "instructor",
            "become an instructor",
            "tutorial",
        ),
        summary="How hosting a class works, and how to become an instructor.",
        url_name="classes:teach_why",
        target="classes.start-tutorial",
        steps=(
            "Press Host a Class in the sidebar. It shows what you get and how a class runs here.",
            "Press Start the Tutorial and go through the three steps with Next.",
            "On the last one, press Become an Instructor. You land on your Teaching Overview, ready to start a class.",
        ),
    ),
    Guidance(
        key="classes.email-past-students",
        audiences=("instructors",),
        title="Email My Past Students",
        keywords=(
            "students",
            "email",
            "alumni",
            "message",
            "past students",
        ),
        summary="Email the people who took your classes.",
        url_name="hub_compose",
        query={"audience": "students"},
        steps=(
            "Open Teaching, then My Classes, and press Email Students. It starts on My Past Students.",
            "Everyone who took any of your classes gets it once, and you can uncheck anyone first. To email one class instead, pick it under Your students.",
            "Under Feature a class, pick one of your classes to show its photo, date, price and a Register button.",
            "Each email ends with a link that stops your emails to that person.",
        ),
    ),
    Guidance(
        key="classes.gift-a-class",
        audiences=("instructors",),
        title="Gift a Class",
        keywords=(
            "gift",
            "free seat",
            "comp",
            "give a class",
            "free",
        ),
        summary="Give someone a free seat in a class you teach.",
        url_name="classes:teach_dashboard",
        steps=(
            "Open Teaching, then My Classes, and press Gift a Class.",
            "Pick one of your live classes with a seat open, and type the person's email.",
            "They get an email saying they've been gifted the class, then add their name and sign the waiver.",
            "Their seat shows Gifted on your roster. It costs nothing and stays out of your payout.",
        ),
    ),
    Guidance(
        key="classes.welcome-email",
        audiences=("instructors",),
        title="Welcome Email",
        keywords=(
            "welcome email",
            "day of instructions",
            "what to bring",
            "registration email",
            "students",
        ),
        summary="The email each student gets when they sign up for your class.",
        url_name="classes:teach_dashboard",
        target="classes.welcome-email",
        steps=(
            "Open Teaching, then My Classes. Under each class it says Welcome email on or Welcome email off.",
            "Press it to open that class's Emails tab.",
            "Write a subject and a message, turn on Active, and press Save.",
        ),
    ),
    Guidance(
        key="classes.personal-code",
        audiences=("instructors",),
        title="Your Discount Code",
        keywords=(
            "discount",
            "promo code",
            "coupon",
            "code",
            "sale",
        ),
        summary="Your own discount code to share with students.",
        url_name="classes:teach_discount_codes",
        steps=(
            "Open Teaching, then My Classes. Your discount code is at the top. Press Copy to share it.",
            "It works on every class you teach. Share it with anyone.",
            "Open Discount Codes to see every code that works on your classes, and a class's page for the codes on that class.",
        ),
    ),
    Guidance(
        key="classes.review",
        audiences=("admins", "class-reviewers"),
        requires="class-approver",
        title="Class Review",
        keywords=(
            "approve",
            "pending classes",
            "review queue",
            "class review",
        ),
        summary="Review, approve and schedule classes waiting on you.",
        url_name="classes:admin_classes",
        url_kwargs=_review_queue,
        help_key="admin.review-queue",
        steps=(
            "Admins open All Classes from Admin Tools. A guild lead or Class Reviewer presses Review in the review email, or under Needs Attention on Guild Settings.",
            "Approve, request changes or deny each class waiting on you. A request for changes starts a conversation with the instructors.",
            "One email at 8 AM lists every class still waiting on you. A class waiting 3 days or more shows in red on All Classes and on Home for admins.",
        ),
    ),
    # Admin and guild tools
    Guidance(
        key="admin.tools",
        audiences=("admins", "guild-staff"),
        title="Admin Tools",
        keywords=(
            "admin",
            "tools",
            "dashboard",
            "management",
            "staff tools",
        ),
        summary="Every staff and leadership tool you can open.",
        url_name="hub_admin_tools",
        help_key="admin.tools-grid",
        tour="admin",
        steps=(
            "Open Admin Tools, or Guild Tools if you help run a guild, from the sidebar.",
            "Cards are grouped into Admin, Webmaster, your guild and Classes, each in A to Z order. You see only the groups and cards you can use.",
            "If you help run more than one guild, pick the guild at the top of the page.",
        ),
    ),
    # Discord settings (#1270): the role ids the portal keeps in step, on Site Settings' Discord tab.
    Guidance(
        key="admin.discord-settings",
        audiences=("admins",),
        title="Discord Settings",
        keywords=(
            "discord",
            "role ids",
            "channels",
            "server settings",
            "bot",
        ),
        summary="The Discord role ids and channels the portal uses.",
        url_name="hub_admin_site_settings",
        query={"tab": "discord"},
        steps=(
            "Open Site Settings from Admin Tools, under Webmaster, and press the Discord tab.",
            "Under Guild-Role Sync Connection, paste each Discord role id the portal should keep in step. Blank turns that role off.",
            "Under Guild → Discord Role, each guild lists the role ids its members get when they join.",
        ),
        target="admin.discord-role-ids",
    ),
    # The activity log (#1330): the leadership channel's webhook, on Site Settings' Discord tab.
    Guidance(
        key="admin.activity-log",
        audiences=("admins",),
        title="Activity Log",
        keywords=(
            "webhook",
            "activity",
            "log",
            "discord channel",
        ),
        summary="Where the portal posts its activity log on Discord.",
        url_name="hub_admin_site_settings",
        query={"tab": "discord"},
        steps=(
            "Open Site Settings from Admin Tools, under Webmaster, and press the Discord tab.",
            "Under Shared Discord Channels, paste the #member-portal-activity webhook into Activity log webhook, then press Save settings.",
            "Orientations, equipment reservations and classes then post one line there as they happen. Blank posts nothing.",
        ),
        target="admin.activity-log-webhook",
    ),
    Guidance(
        key="admin.payment-report",
        audiences=("admins",),
        title="Payment Report",
        keywords=(
            "payments",
            "revenue",
            "class money",
            "report",
            "payout",
        ),
        summary="What each class took in and who gets paid.",
        url_name="classes:admin_registrations",
        steps=(
            "Open Registrations from Admin Tools and set the date range.",
            "Press Payment Report to open Reconciliation on the same dates.",
        ),
    ),
    Guidance(
        key="admin.reconciliation",
        audiences=("admins",),
        requires="reconciliation",
        title="Reconciliation",
        keywords=(
            "reconcile",
            "payouts",
            "money",
            "accounting",
            "reports",
        ),
        summary="Match what was collected against what was paid out.",
        url_name="billing_admin_reports",
        help_key="admin.reconciliation",
        steps=(
            "Open Reconciliation from Admin Tools. Press a guild's or person's name for a statement of how their total adds up, to print or save as a PDF. Press a Transactions number to see the payments it counts, or a payment's name to see where its money goes.",
            "Owed now is what to pay instructors, Orientors and equipment managers by hand. Not yet due lists shares whose class has not happened yet.",
            "A transfer Stripe is retrying shows in its own column. Do not pay it by hand.",
            "A tour or referral credit waits for you. On the Credits tab, open its ... menu and pick Send through Stripe, Paid by Hand or Paid by Credit.",
            "Snapshots keeps each month as it was. Press Take Snapshot there and pick a month, or any dates, that are over.",
        ),
    ),
    Guidance(
        key="billing.payments",
        audiences=("admins", "guild-staff", "instructors"),
        requires="payments",
        title="Payments and Reports",
        keywords=(
            "payments",
            "charges",
            "refunds",
            "stripe",
            "money",
            "transactions",
        ),
        summary="Every payment you may see, with refunds.",
        url_name="billing_admin_dashboard",
        query={"tab": "payments"},
        steps=(
            "Guild leads and staff open Payments or Reports from their guild's group on Guild Tools, instructors from Classes.",
            "Payments lists what members paid the guilds you run and the classes you teach, cubby rent included. Search it by payer, item, amount or number, and download it as a CSV.",
            "Reports shows what those payments collected and your share of it, for a month or any dates, with CSV and PDF export. Press your guild's name or your own for a statement of how your share adds up.",
            "Transactions lists the payments behind Reports. Press a payment's name there or on Payments to see what happened to it, and print it.",
            "Refunds stay with the treasurer and admins, in a payment's ... menu.",
        ),
    ),
    Guidance(
        key="admin.email-members",
        audiences=("admins", "guild-staff", "instructors"),
        requires="composer",
        title="Email Members",
        keywords=(
            "email",
            "newsletter",
            "announcement",
            "message members",
            "mass email",
        ),
        summary="Write and send email to members.",
        url_name="hub_announcements",
        help_key="announcements.compose",
        steps=(
            "Guild leads and staff open Email Members from their guild's group on Guild Tools, instructors from Classes on Admin Tools or Guild Tools, and admins, leads and staff from the Email Members button on a guild page.",
            "Write one email for a class, a guild, the guild leads, all instructors or everyone, with one image under the message if you like. It also sends an app notification and, for a guild or everyone, a Discord post.",
            "For a guild, turn off Push notification, Email and Post to Discord to post it only at the top of the guild page. Nobody is notified.",
            "Instructors can pick My Past Students to email everyone who took any of their classes.",
            "The Mailing Lists tab opens your guild's mailing list.",
        ),
    ),
    Guidance(
        key="admin.manage-members",
        audiences=("admins",),
        title="Manage Members",
        keywords=(
            "members",
            "people",
            "accounts",
            "users",
            "invite",
            "roles",
        ),
        summary="Find, edit and invite members.",
        url_name="hub_admin_members",
        steps=(
            "Open Members from Admin Tools, press ... beside a member and press Edit Member.",
            "The Permissions tab lists every guild they lead or help run, with a Class Reviewer switch for each, and the Can create events switch.",
            "Add them to a guild's staff, change a title or make them a guild lead from the same tab.",
        ),
    ),
    Guidance(
        key="admin.memberships",
        audiences=("admins",),
        title="Manage Memberships",
        keywords=(
            "membership",
            "join",
            "cancel membership",
            "restart",
            "plans",
            "price",
            "comped",
        ),
        summary="Add, cancel, restart and price memberships.",
        url_name="hub_admin_memberships",
        steps=(
            "Open Memberships from Admin Tools. Press + Add New Member, or ... beside a member to edit, cancel or restart their membership.",
            "Upcoming Members lists who starts later. + Add Upcoming Member starts someone when their orientation is marked oriented; book it then or later.",
            "A later start date keeps the person there until that day. A later last day keeps their access through it.",
            "The Plans tab adds a plan and changes its name or price. Airtable gets every change; nothing here charges anyone.",
        ),
    ),
    # How far people get in the class sign-up form (#1937).
    Guidance(
        key="admin.checkout",
        audiences=("admins",),
        title="Checkout",
        keywords=("checkout", "sign-ups", "registration form", "drop off", "abandoned", "analytics"),
        summary="How far people get when they sign up for a class, and where they stop.",
        url_name="hub_admin_checkout",
        steps=(
            "Open Checkout from Admin Tools. The sentence at the top says where most people leave.",
            "How Far People Get lists each part of the sign-up form in order: how many people reached it and how many left there.",
            "What Stopped Them lists why pressing Next did not go through, most often first.",
            "Abandoned Carts lists who reached the payment page and did not pay, the amount, and whether they came back and paid.",
            "Pick a month, or press Dates for any range. Download CSV and Print / Save as PDF keep the same numbers.",
        ),
    ),
    # The violation register (#1676): every fine sent, for admins and the Guild Executor.
    Guidance(
        key="admin.violations",
        audiences=("admins",),
        title="Violation Register",
        keywords=("fines", "violations", "penalties", "fine register"),
        summary="Every fine a member was sent, and what became of it.",
        url_name="hub_violation_register",
        steps=(
            "Open Violation Register from Admin Tools. Only admins and the Guild Executor see it.",
            "Each row is one fine: who was fined, the guild, the tier, the amount, the outcome, who issued it and the source of authority.",
            "Press Last 6 Months to see only the fines sent in the last 6 months.",
            "A fine still unpaid 30 days after its invoice reads Unpaid over 30 days.",
            "Press ... beside a fine, then View Fine, to open it. Drafts and fines waiting for approval are not listed.",
        ),
    ),
    Guidance(
        key="admin.guilds",
        audiences=("admins",),
        title="Guilds",
        keywords=(
            "guilds",
            "new guild",
            "groups",
            "guild leads",
        ),
        summary="Create and manage every guild.",
        url_name="hub_admin_guilds",
        steps=(
            "Open Guilds from Admin Tools, under Webmaster.",
            "Every guild is one row. Visible to members hides or shows the guild; New Guild puts a gold badge on the guild's page, directory card and sidebar row.",
            "Each switch saves the moment you flip it. Settings opens that guild's settings page.",
        ),
    ),
    Guidance(
        key="admin.events",
        audiences=("admins",),
        requires="events-approver",
        title="Manage Events",
        keywords=(
            "events",
            "approve events",
            "calendar",
            "proposals",
        ),
        summary="Review, publish and unpublish every event.",
        url_name="hub_admin_events",
        help_key="admin.event-review",
        steps=(
            "Open Events from Admin Tools.",
            "Events are listed by what is waiting for a review, scheduled, live and past. Each has its own page with Approve, Request changes, Decline, Duplicate, Unpublish and Delete.",
            "An event published without an announcement is marked Not announced, with Announce now for when it is time.",
        ),
    ),
    Guidance(
        key="admin.site-activity",
        audiences=("admins",),
        title="Site Activity",
        keywords=(
            "activity",
            "audit log",
            "history",
            "changes",
            "log",
        ),
        summary="What happened across the portal, newest first.",
        url_name="manage_activity",
        help_key="admin.activity",
        steps=(
            "Open Activity Log from Admin Tools, under Webmaster.",
            "The Email Queue tab shows what waits for the 8 AM review email, the reminders going out in the next 24 hours, and the morning emails sent this week.",
        ),
    ),
    Guidance(
        key="admin.email-log",
        audiences=("admins",),
        title="Email Log",
        keywords=(
            "emails sent",
            "delivery",
            "bounced",
            "email history",
            "log",
        ),
        summary="Every email the portal sent, and to whom.",
        url_name="manage_activity",
        query={"tab": "emails"},
        help_key="admin.activity",
        target="activity.email-search",
        steps=(
            "Open Activity Log from Admin Tools, under Webmaster, and pick Email Log.",
            "Type part of an address into Recipient to see every email sent to that person.",
            "Pick a Type, a Status or From and To dates to narrow the list. The count above it shows how many were sent and how many failed.",
        ),
    ),
    Guidance(
        key="admin.new-members",
        audiences=("admins",),
        title="New Members",
        keywords=(
            "new members",
            "signups",
            "joined",
            "growth",
        ),
        summary="Members who joined recently.",
        url_name="manage_activity",
        query={"tab": "newmembers"},
        help_key="admin.activity",
        target="activity.new-members",
        steps=(
            "Open Activity Log from Admin Tools, under Webmaster, and pick New Members.",
            "Each member added from Airtable shows when they were added, where their welcome email stands and when they first signed in. Pick 30, 60 or 90 days, or turn on Never signed in.",
            "Can't find someone? Type a name or email to search the portal and Airtable together and see where they stand.",
        ),
    ),
    Guidance(
        key="admin.discount-codes",
        audiences=("admins",),
        title="Discount Codes",
        keywords=(
            "discount",
            "promo code",
            "coupon",
            "sale",
            "codes",
        ),
        summary="Create and manage class discount codes.",
        url_name="classes:admin_discount_codes",
        help_key="admin.discount-codes",
        steps=(
            "Open Discount Codes from Admin Tools.",
            "Re-assign a code to another class run. Each run shows its date and whether it is a draft or waiting for review.",
        ),
    ),
    # Feedback and account
    Guidance(
        key="feedback.requests",
        audiences=("members",),
        title="Feedback",
        keywords=(
            "bug",
            "report a problem",
            "feature request",
            "idea",
            "suggestion",
            "contact",
        ),
        summary="Send a bug report, an idea or feedback, and follow it.",
        url_name="hub_beta_feedback",
        steps=(
            "Open Suggest A Feature or Leave Feedback in the sidebar.",
            "Each of your requests has a conversation. When the team replies you get a notice, and you can reply back with photos.",
            "A closed request says what to do instead. You can still reply if you need more help.",
        ),
    ),
    # Assign a feedback request to the one person who can act on it (#1678): admins, from the request page.
    Guidance(
        key="feedback.inbox-assign",
        audiences=("admins",),
        title="Assign a Feedback Request",
        keywords=("assign", "assignee", "hand off", "feedback inbox"),
        summary="Hand a feedback request to the person who can fix it; they are emailed and can reply.",
        url_name="hub_admin_feedback_inbox",
        steps=(
            "Open a request in the Feedback Inbox and press Assign on the Assigned To card.",
            "Type to narrow the list, pick a person, then press Assign and Email. They get an email with the request and a link to it.",
            "They can open that request and reply to the sender, even when they are not an admin. The inbox shows who has each one.",
        ),
    ),
    # Edit or delete a posted message on any thread (#1140): the Feedback page is every member's own thread.
    Guidance(
        key="feedback.edit-messages",
        audiences=("members",),
        title="Edit or Delete a Message",
        keywords=(
            "edit message",
            "delete message",
            "typo",
            "change",
        ),
        summary="Change or delete a message you sent.",
        url_name="hub_beta_feedback",
        target="feedback.edit-messages",
        steps=(
            "On any conversation, press the ... beside a message you wrote. Admins see it on every message.",
            "Press Edit to change the words or remove a photo, then Save. The message then says edited.",
            "Press Delete and confirm to take it off the thread for everyone, photos too.",
            "Nobody is notified when you edit or delete.",
        ),
    ),
    Guidance(
        key="tours.hours",
        audiences=("members",),
        requires="tour-guide",
        title="Tour Hours",
        keywords=(
            "tour guide",
            "tours",
            "my tours",
            "availability",
        ),
        summary="Your tours and the hours visitors can book you.",
        url_name="tours:upcoming",
        target="tours.my-hours",
        steps=(
            "Press Tours in the sidebar, then My Hours.",
            "Every Week is for hours that repeat. If your schedule changes from week to week, use Available On.",
            "Press + Add Dates, tap the days you are free, set From and Until, tick Tours under Open To, then press Add.",
            "Visitors can book tours on those dates. Delete a date from the list if your plans change.",
            "Under Booking Notice, pick how far ahead visitors must book you, from No notice to 2 weeks.",
        ),
    ),
    Guidance(
        key="tours.confirm-mode",
        audiences=("members",),
        title="Confirming Bookings",
        keywords=(
            "confirm tours",
            "approve tours",
            "booking mode",
            "auto accept",
        ),
        summary="Choose whether you confirm each tour before it is booked.",
        url_name="hours:my_hours",
        target="tours.confirm-mode",
        steps=(
            "Open My Hours from the Tours page. Confirming Bookings sits under Booking Notice.",
            "Confirm Automatically books every visitor at once. It is where every guide starts.",
            "Confirm First makes each website booking a request that holds its seats until you press Confirm or Decline on Upcoming.",
            "Your choice saves as soon as you tap it. Bookings at the front desk kiosk are always confirmed at once.",
        ),
    ),
    # My Hours (#1300): one person's time for every kind they give, tours and orientations together.
    Guidance(
        key="hours.my-hours",
        audiences=("members",),
        title="My Hours",
        keywords=(
            "availability",
            "schedule",
            "hours",
            "calendar",
            "when I'm free",
        ),
        summary="Set your hours for tours and orientations.",
        url_name="hours:my_hours",
        steps=(
            "Open My Hours from the Tours page, Edit Hours on a guild's or tool's Orientations, or Your Hours on Manage Bookings.",
            "Set your hours once under Every Week or Available On, and tick what they are open to: Tours and each orientation you give.",
            "A booking for one closes that time for the others. Classes you teach and busy times in your Google Calendar close it too.",
            "To discount an orientation at some of your times, press Sliding scale or Percent off under Price for these times.",
            "Add Day Off once for everything. Bookings already made stay booked.",
        ),
    ),
    Guidance(
        key="tours.calendar",
        audiences=("members",),
        requires="tour-guide",
        title="Tours Calendar and Bookings",
        keywords=(
            "tour calendar",
            "gaps",
            "coverage",
            "schedule",
        ),
        summary="Every tour and the gaps nobody covers yet.",
        url_name="tours:calendar",
        target="tours.gaps",
        steps=(
            "Press Tours in the sidebar, then Calendar, to see every guide's hours and tours.",
            "Open Tour Hours lists the hours nobody covers on each day. Press Add My Hours beside one to add your hours for that day and time.",
            "Upcoming lists every guide's tours. Use the chips and the Guide menu to narrow it, and the ... on a row for what you can do.",
            "Press Notes on any tour to leave a note for the other guides. On your own tours you can also email it to the visitor.",
        ),
    ),
    Guidance(
        key="tours.mark-and-cancelled",
        audiences=("members",),
        requires="tour-guide",
        title="Mark a Tour, and Cancelled Tours",
        keywords=(
            "attended",
            "no show",
            "late visitor",
            "cancelled tours",
            "lapsed",
        ),
        summary="Mark who came, and see tours that were cancelled or lapsed.",
        url_name="tours:upcoming",
        target="tours.cancelled",
        steps=(
            "Press Tours in the sidebar. A tour stays on Upcoming until it ends, so a late visitor's tour is still there.",
            "Once it starts, press the ... on it, then Mark Attended or Mark No Show.",
            "After it ends it moves to Past. You can still mark it there, any time.",
            "Press Cancelled to see tours that were cancelled, declined, or lapsed because nobody confirmed them in time.",
        ),
    ),
    Guidance(
        key="tours.follow-up",
        audiences=("members",),
        requires="tour-guide",
        title="Tour Follow Up Email",
        keywords=(
            "past tours",
            "follow up",
            "attended",
            "no show",
        ),
        summary="Tours already given, and how each went.",
        url_name="tours:past",
        steps=(
            "Press Tours in the sidebar, then Past.",
            "On a tour you gave, press the ... and then Send Follow Up. The guest gets the Tour Follow Up email, signed with your name and email.",
            "The row then says when it went and who sent it. Send Follow Up Again asks first, so a guest never gets it twice by accident.",
            "Admins can have it go out on its own: on Settings, under Follow Up Email, set how many hours after the tour.",
        ),
    ),
    Guidance(
        key="tours.send-reminder",
        audiences=("members",),
        requires="tour-guide",
        title="Send a Tour Reminder",
        keywords=(
            "reminder",
            "remind visitor",
            "booked today",
            "last minute tour",
        ),
        summary="Email a visitor their tour reminder now.",
        url_name="tours:upcoming",
        target="tours.send-reminder",
        steps=(
            "Press Tours in the sidebar. On Upcoming, press the ... on your tour, then Send Reminder.",
            "The visitor gets the tour reminder email now, with the time, the address and the calendar invite. Use it for a tour booked after that morning's reminders went.",
            "Visitors also get it on their own on the morning of their tour, unless they booked after that morning's reminders went. A tour you reminded is not reminded again.",
            "Send Reminder Again asks first, so a visitor never gets it twice by accident.",
        ),
    ),
    Guidance(
        key="tours.trade",
        audiences=("members",),
        requires="tour-guide",
        title="Trade a Tour",
        keywords=(
            "swap",
            "trade",
            "give away tour",
            "cover",
        ),
        summary="Hand a tour to another guide.",
        url_name="tours:upcoming",
        target="tours.trade",
        steps=(
            "Press Tours in the sidebar. On Upcoming, press the ... on your tour, then Trade this tour.",
            "Pick the guide to trade it to, add a note if you like, and press Send Trade. It stays yours until they accept.",
            "They press Accept Trade or Decline on the tour's row. Once they accept it is theirs, and the visitor gets an email naming their new guide.",
            "On another guide's tour, Take this tour asks them for it. It moves to you when they press Approve.",
        ),
    ),
    Guidance(
        key="tours.add-tour",
        audiences=("members",),
        requires="tour-guide",
        title="Add a Tour",
        keywords=(
            "new tour",
            "book a tour",
            "add tour",
            "visitor",
        ),
        summary="Book a tour for a visitor yourself.",
        url_name="tours:upcoming",
        target="tours.add-tour",
        steps=(
            "Press Tours in the sidebar. On Upcoming, press + Add a Tour.",
            "Type the visitor's name and an email or a phone, then the date, start time and how many people.",
            "Press Save. A tour still to come goes on Upcoming, and a visitor who gave an email gets the confirmation with a calendar invite. One you already gave goes on Past to mark.",
        ),
    ),
    Guidance(
        key="tours.give",
        audiences=("members",),
        title="Give Tours",
        keywords=(
            "tour guide",
            "give tours",
            "volunteer",
            "lead tours",
        ),
        summary="How to become a tour guide.",
        url_name="tours:give",
        steps=(
            "Press Tours in the sidebar. If you don't give tours yet, it opens Give Tours.",
            "Read why giving tours is worth it, then press Start the Tutorial.",
            "Go through the five steps with Next. On the last one, press Become a Tour Guide.",
            "You land on Tours as a Limited Tour Guide: you see every tour and give tours to friends and family. An admin can make you a Full Tour Guide, whose hours visitors book.",
        ),
    ),
    Guidance(
        key="social.submit",
        audiences=("members",),
        keywords=("instagram", "social media", "post", "share photos", "upload", "caption"),
        summary="Send photos, videos and a caption to the social media team for Instagram.",
        title="Submit Content",
        url_name="social:submit",
        steps=(
            "Press Social Media in the sidebar. It opens Submit Content.",
            "Write a caption, add any Instagram handles to tag, and choose your photos and videos. The counts under the caption show how close you are to Instagram's limits.",
            "Press Submit and keep the page open until every file is done. The social media team takes it from there.",
            "Under My Submissions, press Edit or Delete on anything not posted yet. For a scheduled post, the social media team has to approve first.",
        ),
    ),
    Guidance(
        key="social.team",
        audiences=("members", "admins"),
        requires="social-manager",
        keywords=("instagram", "social media", "inbox", "content calendar", "schedule post", "boost", "archive"),
        summary="Review what members sent in, schedule and boost posts, and keep the archive of what went out.",
        title="Social Media Team Tabs",
        url_name="social:inbox",
        steps=(
            "Press Social Media in the sidebar, then Inbox, to see what members sent in. Schedule a post for a day, set an optional boost, or decline it.",
            "Content Calendar shows every scheduled post by day. Drag one to another day, or open it to download its files and copy the caption.",
            "After sharing a post on Instagram, press Mark as Posted with its link. It moves to the Archive.",
        ),
    ),
    Guidance(
        key="sell.your-work",
        audiences=("members",),
        requires="piece-sales",
        keywords=("sell", "sell my work", "piece", "price", "shelf", "qr label"),
        summary="List pieces you made to sell from the shelf, with photos, a price and how many you have.",
        title="Sell Your Work",
        url_name="sell:pieces",
        tour="sell-your-work",
        steps=(
            "Press Sell Your Work in the sidebar, then New Piece.",
            "Add one or more photos (the first is the cover), a title, a short description, your price (what it sells for before card fees, $1 or more) and how many you have. Add any members who made it with you. Under the price you see the shelf price shoppers pay and your exact share of each sale.",
            "Press Post to put it on sale, or Save Draft to keep it hidden until you post it from the ... menu. Then Print Label from the ... menu and put the label beside the piece on the shelf.",
            "A shopper scans the QR code and pays by card. Each sale shows under the piece with your share and when it is paid.",
        ),
    ),
    Guidance(
        key="social.newsletter",
        audiences=("members", "admins"),
        requires="social-manager",
        keywords=("newsletter", "mailchimp", "class catalog email", "monthly email", "send test", "build catalog"),
        summary="Build the month's class newsletter or Instagram catalog, test the newsletter on your phone, then send it to the list.",
        title="Monthly Class Newsletter",
        url_name="social:newsletter",
        steps=(
            "Press Social Media in the sidebar, then Newsletter. Pick a month and press Build Newsletter, or Build Again when it says classes have changed. The month's Instagram catalog has its own button.",
            "Press Send Me a Test and read it on your phone, in dark mode too.",
            "Press Send to the List. It opens only once a test of that exact version has gone out.",
            "If Mailchimp hasn't confirmed the send, the page says Sending. Wait a few minutes, then press Check with Mailchimp.",
        ),
    ),
    Guidance(
        key="social.settings",
        audiences=("members", "admins"),
        requires="social-manager",
        keywords=("social media settings", "boost budget", "monthly budget", "posting rules", "instagram"),
        summary="Set the monthly boost budget and read the rules every post is dated and boosted by.",
        title="Social Media Settings and Boost Budget",
        url_name="social:settings",
        steps=(
            "Press Social Media in the sidebar, then Settings. Set the monthly boost budget every kind of boost counts against.",
            "The Content Calendar shows each month's planned boost spend against the budget, in red when it goes over.",
            "Click any post on the calendar or in My Submissions to open it in a popup.",
        ),
    ),
    Guidance(
        key="tours.get-set-up",
        audiences=("members",),
        requires="tour-guide",
        title="Get Set Up as a Tour Guide",
        keywords=(
            "tour guide",
            "onboarding",
            "steps",
            "badge",
        ),
        summary="The steps to get set up as a tour guide.",
        url_name="tours:upcoming",
        target="tours.get-set-up",
        steps=(
            "Press Tours in the sidebar. Get Set Up sits at the top while you have steps left.",
            "Each step opens when you get to it. Most tick themselves once you do the thing: connect your calendar, set your hours, give your first tour.",
            "Finish every step to earn the Tour Guide badge on your Member Directory card.",
            "The Guide tab has the full guide, kept up to date by admins on the wiki.",
        ),
    ),
    Guidance(
        key="tours.priority-hours",
        audiences=("admins",),
        title="Tour Priority Hours",
        keywords=(
            "priority",
            "tour guide",
            "assign",
            "hours",
        ),
        summary="Give one guide the first pick of tours in set hours.",
        url_name="tours:settings",
        target="tours.priority-hours",
        steps=(
            "Press Tours in the sidebar, then Settings. Priority Hours is under the Tour Settings cards.",
            "Press + Add Priority Hours and pick the Guide, the Day, From and Until. It saves itself.",
            "Inside those hours, a visitor booking a time nobody has booked yet gets that guide whenever they can give it.",
            "To stop it, press Delete on the row and confirm. Tours already booked stay as they are.",
        ),
    ),
    Guidance(
        key="permissions.get-set-up",
        audiences=("members",),
        title="Get Set Up for a New Permission",
        keywords=(
            "permission",
            "onboarding",
            "badge",
            "get set up",
            "new role",
        ),
        summary="The steps for a permission you were just given.",
        url_name="hub_member_directory",
        steps=(
            "Given a permission such as Calendar Administrator or Space Manager? The page it opens shows a Get Set Up card at the top.",
            "Most steps tick themselves as you do the work, such as reviewing your first proposal. A reading step ends with Got It.",
            "Finish every step to earn that permission's badge on your Member Directory card.",
            "Open the Guide from the card for the full guide, kept up to date by admins on the wiki.",
            "Hide the card and it stays hidden. Reset Tutorials on the Account tab of Settings brings it back.",
        ),
    ),
    Guidance(
        key="account.notifications",
        audiences=("members",),
        keywords=("unsubscribe", "stop emails", "turn off emails", "email settings", "push", "alerts", "mute"),
        summary="Choose which emails and app notifications the portal sends you.",
        title="Notification Settings",
        url_name="hub_user_settings",
        query={"tab": "notifications"},
        help_key="settings.notifications",
        steps=(
            "Open Settings from your profile menu and press Notifications.",
            "Turn push on with Push On This Device. In the iPhone and Android apps it works once the app is up to date.",
        ),
    ),
    Guidance(
        key="account.profile",
        audiences=("members",),
        title="Your Profile",
        keywords=(
            "name",
            "preferred name",
            "legal name",
            "display name",
            "privacy",
        ),
        summary="Choose the name other members see.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        help_key="settings.profile",
        target="account.name-shown",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under your preferred name, pick what other members see: your preferred name only, or with your legal first name and last initial, or with your full legal name.",
            "Staff always see both names, and public pages show only your preferred name.",
        ),
    ),
    Guidance(
        key="account.discord",
        audiences=("members",),
        title="Discord",
        keywords=(
            "discord",
            "connect",
            "link account",
            "server",
            "roles",
            "chat",
        ),
        summary="Connect your Discord account to the Past Lives server.",
        url_name="hub_user_settings",
        query={"tab": "notifications"},
        target="account.discord-reconnect",
        steps=(
            "Open Settings from your profile menu and press Notifications.",
            "Press Connect Discord and approve on Discord. You are put on the Past Lives Discord server with a role for each of your guilds.",
            "Connected but not on the server? Press Reconnect Discord.",
        ),
    ),
    # The Settings sections no help key marks (#1477), so search finds and rings each one.
    Guidance(
        key="account.directory",
        audiences=("members",),
        title="Member Directory Listing",
        keywords=("directory", "privacy", "hide me", "listed", "visibility", "who can see"),
        summary="Choose what other members see when they look you up.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.directory",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under Member Directory, choose what other members see when they look you up. Anything off stays private to staff.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.birthday",
        audiences=("members",),
        title="Your Birthday",
        keywords=("birthday", "birth date", "date of birth", "born", "birth year"),
        summary="Add your birthday and choose whether other members see it.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.birthday",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under Birthday, pick a month and day. The year is optional, and only admins can see it.",
            "It starts Hidden. Press Hidden to switch it to Members Only and show the month and day on your card while you are listed in the Member Directory.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.spaces-map",
        audiences=("members",),
        title="Your Name on the Spaces Map",
        keywords=("map", "studio", "shelf", "show my name", "spaces", "occupied"),
        summary="Show your name on your studio or shelf on the Spaces map.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.spaces-map",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under Spaces Map, switch it on to show your name and a small profile card on your studio or shelf. Off, your space just shows as occupied.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.commissions",
        audiences=("members",),
        title="Open for Commissions",
        keywords=("commissions", "custom work", "hire me", "contract work", "for hire", "consulting"),
        summary="Show a badge saying you welcome commissions and custom work.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.commissions",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under Open for Commissions, switch on Open for commissions! and add a note about the work you take on.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.marketing",
        audiences=("members",),
        title="Marketing Opportunities",
        keywords=("feature my work", "marketing", "promote", "publicity", "showcase"),
        summary="Say whether you would like us to feature your work.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.marketing",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Under Marketing Opportunities, pick your answer. It is private and never shows on your directory card.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.instructor-profile",
        audiences=("instructors",),
        title="Instructor Profile",
        keywords=("instructor page", "instructor bio", "teaching profile", "public page", "learners"),
        summary="What learners see on your public instructor page.",
        url_name="hub_user_settings",
        query={"tab": "profile"},
        target="account.instructor-profile",
        steps=(
            "Open Settings from your profile menu and press Profile.",
            "Press Instructor at the top of your profile and write About me as an instructor.",
            "Press Save Profile.",
        ),
    ),
    Guidance(
        key="account.guided-tours",
        audiences=("members",),
        title="Guided Tours Setting",
        keywords=("guided tours", "walkthrough", "tips", "show me around", "popups"),
        summary="Turn the guided tours offered on your first visits on or off.",
        url_name="hub_user_settings",
        query={"tab": "notifications"},
        target="account.guided-tours",
        steps=(
            "Open Settings from your profile menu and press Notifications.",
            "Under Guided Tours, switch Offer guided tours on or off and press Save.",
        ),
    ),
    Guidance(
        key="account.payouts",
        audiences=("members",),
        requires="payee",
        title="Payouts",
        keywords=("get paid", "stripe", "earnings", "bank", "direct deposit", "payout"),
        summary="Get paid through Stripe, and see what you earned.",
        url_name="hub_user_settings",
        query={"tab": "payouts"},
        target="account.payouts",
        steps=(
            "Open Settings from your profile menu and press Payouts. It shows when you teach, run orientations or have earnings.",
            "Press Set up payouts and finish signing up on Stripe.",
            "Your earnings lists what you earned.",
        ),
    ),
    Guidance(
        key="account.devices",
        audiences=("members",),
        title="Signed In Devices",
        keywords=("face id", "fingerprint", "biometric", "phone", "revoke", "sign in"),
        summary="Phones that sign you in with your face or fingerprint.",
        url_name="hub_user_settings",
        query={"tab": "account"},
        target="account.devices",
        steps=(
            "Open Settings from your profile menu and press Account.",
            "Signed In Devices lists each phone that can sign you in with your face or a fingerprint. Press Revoke to stop one.",
        ),
    ),
    Guidance(
        key="account.password",
        audiences=("members",),
        title="Password",
        keywords=("password manager", "sign in", "log in", "forgot", "change password", "security"),
        summary="Sign in with a password instead of an emailed code.",
        url_name="hub_user_settings",
        query={"tab": "account"},
        target="account.password",
        steps=(
            "Open Settings from your profile menu and press Account.",
            "Under Password, press Set Password and confirm it's you with the code we email you.",
            "Type your new password twice and press Save. Next time, press Log in with password on the login page.",
            "Forgot it? Sign in with an emailed code, then change it here.",
        ),
    ),
    Guidance(
        key="account.tutorials",
        audiences=("members",),
        title="Reset Tutorials",
        keywords=("tutorial", "get set up", "get started", "hidden", "bring back", "show again"),
        summary="Bring back every Get Set Up card and Get Started checklist you hid.",
        url_name="hub_user_settings",
        query={"tab": "account"},
        target="account.tutorials",
        steps=(
            "Open Settings from your profile menu and press Account.",
            "Under Tutorials, press Reset Tutorials. Every Get Set Up card and Get Started you hid shows again.",
        ),
    ),
    # Settings > API (#1792): an admin's own token for the Member Portal API.
    Guidance(
        key="account.api-token",
        audiences=("admins",),
        title="API Token",
        keywords=("api", "token", "key", "developer", "frontend", "website", "integration"),
        summary="Make, replace or revoke your own token for the Member Portal API.",
        url_name="hub_user_settings",
        query={"tab": "api"},
        target="account.api-token",
        steps=(
            "Open Settings from your profile menu and press API.",
            "Press Create Token and copy the key. It shows once; after that you see only its last five characters.",
            "To stop a token working, open the ... menu on it and pick Replace Token or Revoke Token.",
        ),
    ),
    Guidance(
        key="account.delete",
        audiences=("members",),
        title="Delete Your Account",
        keywords=("delete account", "close account", "remove my data", "danger zone", "cancel account"),
        summary="Remove your personal info from Past Lives for good.",
        url_name="hub_user_settings",
        query={"tab": "account"},
        target="account.delete",
        steps=(
            "Open Settings from your profile menu and press Account.",
            "Under Danger Zone, press Delete My Account and confirm. It does not cancel a paid subscription managed outside this site.",
        ),
    ),
)

#: Every registered feature by key. ``tests/core/guidance_spec.py`` holds each key to
#: ``KEY_PATTERN``, each ``tour`` to ``TOURS``, each ``help_key`` to ``HELP_KEYS`` and each
#: ``url_name`` to the URLconf.
GUIDANCE: dict[str, Guidance] = {guidance.key: guidance for guidance in _GUIDANCE_LIST}


def covers(key: str, feature: str) -> bool:
    """Whether ``key`` is ``feature`` or an area over it (``guild`` covers ``guild.cubbies``)."""
    return feature == key or feature.startswith(key + ".")


def registered(key: str) -> bool:
    """Whether ``key`` is a registered feature or an area with one under it: what a badge or a button may name."""
    return any(covers(key, found) for found in GUIDANCE)


#: What an area key is called where a title is needed (a button's label, the modal's title); any other area keeps its own name.
AREA_TITLES = {"admin": "Admin Tools", "guild": "Guilds", "home": "Home", "classes": "Classes", "account": "Settings"}


def title_for(key: str) -> str:
    """What ``key`` is called: the registered title, :data:`AREA_TITLES` for an area, else the key's last segment in Title Case."""
    if key in GUIDANCE:
        return GUIDANCE[key].title
    return AREA_TITLES.get(key) or key.rsplit(".", 1)[-1].replace("-", " ").title()


def url_for(key: str, member: Member) -> str:
    """Where ``key`` lives for ``member``, resolved lazily so this module imports without Django.

    Raises ``KeyError`` for an unregistered key and ``ValueError`` when the member has nothing to
    open it on (a guild tab for a member in no guild); the caller hides the link.
    """
    guidance = GUIDANCE[key]
    return guidance.url(guidance.url_kwargs(member) if guidance.url_kwargs is not None else {})
