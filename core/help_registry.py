"""The help-key registry — the in-code spine of the help center.

Every hoverable Info View target, guided-tour step, and help deep link resolves
through this module. Keys are ``<area>.<action-slug>`` (lowercase, dots and
hyphens only — ``KEY_PATTERN`` is THE regex; companion specs import it rather
than restating their own). Entries may land before their articles ship:
``url_for`` degrades to ``/help/`` until the article is seeded and published.

Cross-app by design (hub renders it, core serves it as JSON, tours reference
it), so it lives in ``core`` — but the article lookup imports ``membership``
lazily to keep ``core`` import-clean.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from core.guidance import _a_listed_class, _a_taught_class, _guild_slug, _staffed_guild_pk

if TYPE_CHECKING:
    from membership.models import Member


@dataclass(frozen=True)
class HelpPage:
    """The page a help key's control sits on, so top bar search (#1477) lists it and rings it on arrival.

    ``url_name``, ``url_kwargs`` and ``query`` (a tab) place it as :class:`core.guidance.Guidance`
    places a feature, and ``audiences`` and ``requires`` (a :data:`core.search.GATES` key) decide
    who is offered it, as a feature's do; nothing defaults open. ``keywords`` are the other words
    someone might type for it. Search shows the key's own title and short text.
    """

    url_name: str
    audiences: tuple[str, ...]
    keywords: tuple[str, ...]
    query: dict[str, str] | None = None
    url_kwargs: Callable[[Member], dict[str, Any]] | None = None
    requires: str = ""


def _on(url_name: str, *keywords: str, audiences: tuple[str, ...] = ("members",), **place: Any) -> HelpPage:
    """A page every member may open unless ``audiences`` says otherwise."""
    return HelpPage(url_name=url_name, audiences=audiences, keywords=keywords, **place)


def _guild(tab: str | None, *keywords: str) -> HelpPage:
    """A tab (or the overview) of the viewer's guild page."""
    return _on("hub_guild_detail", *keywords, url_kwargs=_guild_slug, query={"tab": tab} if tab else None)


def _guild_settings(tab: str | None, *keywords: str, url_name: str = "hub_guild_edit") -> HelpPage:
    """A tab of the settings of a guild the viewer runs."""
    return _on(
        url_name,
        *keywords,
        audiences=("guild-staff",),
        url_kwargs=_staffed_guild_pk,
        query={"tab": tab} if tab else None,
    )


def _settings(tab: str, *keywords: str) -> HelpPage:
    """A tab of the viewer's own Settings."""
    return _on("hub_user_settings", *keywords, query={"tab": tab})


def _teaching(url_name: str, *keywords: str, **place: Any) -> HelpPage:
    """A teaching portal page, for instructors."""
    return _on(url_name, *keywords, audiences=("instructors",), **place)


def _selling(url_name: str, *keywords: str) -> HelpPage:
    """A Sell Your Work page, behind its own gate as the ``sell.your-work`` feature is (#1579)."""
    return _on(url_name, *keywords, requires="piece-sales")


_SENDERS = ("admins", "guild-staff", "instructors")  # who Email Members is for, as admin.email-members has it


class HelpKeyEntry(TypedDict):
    """One registry entry — the contract Specs B/C/D consume."""

    title: str  # short human label, e.g. "Rank your top 3"
    short_text: str  # 1-2 plain sentences for the Info View hover panel (<= 200 chars)
    article_slug: str | None  # WikiArticle.slug the key deep-links into; None = annotation-only key
    anchor: str | None  # heading id inside that article ([a-z0-9-]+; convention: key with "." -> "-");
    #   None when article_slug is None
    page: NotRequired[HelpPage]  # where its control sits, for search (#1477); a key in NO_PAGE has none


HELP_KEYS: dict[str, HelpKeyEntry] = {
    "voting.rank-guilds": {
        "title": "Rank your top 3",
        "short_text": (
            "Pick your 1st, 2nd, and 3rd choice guilds. Your ballot sticks and counts every month until you change it."
        ),
        "article_slug": "guild-voting",
        "anchor": "voting-rank-guilds",
        "page": _on("hub_guild_voting", "vote", "ballot", "funding", "rank", "top 3"),
    },
    "orientation.book-slot": {
        "title": "Book an orientation",
        "short_text": (
            "Pick an open slot to get oriented on a guild's space and tools. "
            "Your booking counts once a guild lead confirms it."
        ),
        "article_slug": "getting-oriented",
        "anchor": "orientation-book-slot",
        "page": _guild("orientations", "training", "sign off", "checkout", "book", "certification"),
    },
    "teach.create-class": {
        "title": "Create a class",
        "short_text": (
            "Draft a class and submit it. The portal opens once an admin says yes to your note about hosting. "
            "A guild lead or admin reviews every class before it goes live."
        ),
        "article_slug": "become-an-instructor",
        "anchor": "teach-create-class",
        "page": _teaching("classes:teach_overview", "new class", "draft", "host", "class builder"),
    },
    "teach.become-instructor": {
        "title": "Host a class",
        "short_text": (
            "Tell us what you would like to host and an admin reads every note. "
            "Once they say yes the teaching portal opens; every class is still reviewed before it publishes."
        ),
        "article_slug": "become-an-instructor",
        "anchor": "teach-become-instructor",
        "page": _on("classes:teach_why", "teach", "instructor", "host a class", "apply"),
    },
    "guild.manage-staff": {
        "title": "Manage guild staff",
        "short_text": (
            "Add co-leads, secretaries, treasurers, and orientors on the Staff tab. "
            "Every staff role carries full lead authority."
        ),
        "article_slug": "guild-staff-roles",
        "anchor": "guild-manage-staff",
        "page": _guild_settings("staff", "co-lead", "officers", "orientor", "treasurer", "secretary"),
    },
    "calendar.subscribe": {
        "title": "Subscribe to the calendar",
        "short_text": (
            "Subscribe to the Member or Public calendar from Apple Calendar or Google Calendar "
            "and it stays in sync in your own calendar app, or download a one-time .ics."
        ),
        "article_slug": "community-calendar",
        "anchor": "calendar-subscribe",
        "page": _on("hub_community_calendar", "ical", "ics", "google calendar", "apple calendar", "sync", "feed"),
    },
    "directory.search-filter": {
        "title": "Search the directory",
        "short_text": (
            "Search the member directory by name or skill to find other members. "
            "Each member controls what their profile shows."
        ),
        "article_slug": "member-directory",
        "anchor": "directory-search-filter",
        "page": _on("hub_member_directory", "find a member", "people", "skills", "who knows", "look up"),
    },
    "home.dashboard": {
        "title": "Your home dashboard",
        "short_text": (
            "Your home base: what's coming up, the latest from your guilds, and quick links into the rest of the Member Portal."
        ),
        "article_slug": "welcome-to-fog",
        "anchor": "home-dashboard",
    },
    "guild.join-leave": {
        "title": "Follow a guild",
        "short_text": (
            "Following a guild gets you its announcements, puts you on its roster, and gives you "
            "its Discord role. Choose your guilds from the Guilds tab in Settings."
        ),
        "article_slug": "guilds-and-guild-pages",
        "anchor": "guild-join-leave",
        "page": _guild(None, "follow", "join", "leave", "unfollow", "guild role"),
    },
    "orientation.request-custom-time": {
        "title": "Request a custom time",
        "short_text": (
            "If no posted time works, propose your own. A guild lead still has to confirm it. "
            "Only shown when the guild allows custom requests."
        ),
        "article_slug": "getting-oriented",
        "anchor": "orientation-request-custom-time",
        "page": _guild("orientations", "propose a time", "custom time", "different time", "training"),
    },
    "orientation.cancel-booking": {
        "title": "Cancel your orientation",
        "short_text": (
            "Cancel from the guild page or any orientation email, before or after it's confirmed. "
            "Request a new time whenever you're ready."
        ),
        "article_slug": "getting-oriented",
        "anchor": "orientation-cancel-booking",
        "page": _guild("orientations", "cancel", "reschedule", "unbook", "training"),
    },
    "orientation.pick-a-time": {
        "title": "Pick a time",
        "short_text": (
            "Open windows of orientor time. Choose a window and pick the start that suits you; "
            "the guild still confirms it like any other booking."
        ),
        "article_slug": "getting-oriented",
        "anchor": "orientation-pick-a-time",
        "page": _guild("orientations", "time slot", "book", "available times", "training"),
    },
    "voting.monthly-cycle": {
        "title": "The monthly voting cycle",
        "short_text": (
            "Each cycle is a calendar month, closing on its last day. Minutes into the new month the standings "
            "are snapshotted and results are emailed to every active member automatically."
        ),
        "article_slug": "guild-voting",
        "anchor": "voting-monthly-cycle",
    },
    "voting.live-standings": {
        "title": "Live standings",
        "short_text": (
            "Watch the tally move all month. Current Standings is live; Last Month's Results shows the latest "
            "locked-in snapshot and funding split."
        ),
        "article_slug": "guild-voting",
        "anchor": "voting-live-standings",
        "page": _on("hub_guild_voting", "results", "leaderboard", "standings", "votes"),
    },
    "class.register": {
        "title": "Register for a class",
        "short_text": (
            "Sign up from the class page. No account needed. You pay through a secure checkout. Have a "
            "discount code? Type it in the box on the form. A total of $0 after discounts confirms right away."
        ),
        "article_slug": "taking-a-class",
        "anchor": "class-register",
        "page": _on(
            "classes:public_class_detail",
            "sign up",
            "enroll",
            "buy a ticket",
            "book a class",
            url_kwargs=_a_listed_class,
        ),
    },
    "class.join-waitlist": {
        "title": "Join the waitlist",
        "short_text": (
            "Sold-out class? Join the waitlist free. When a spot opens, "
            "the next person in line gets an email with a link to claim it."
        ),
        "article_slug": "taking-a-class",
        "anchor": "class-join-waitlist",
    },
    "class.manage-registration": {
        "title": "Manage your registration",
        "short_text": (
            "Your confirmation email has a personal link to view or cancel your registration — "
            "no login needed. Refunds for paid classes are handled by an admin."
        ),
        "article_slug": "taking-a-class",
        "anchor": "class-manage-registration",
    },
    "calendar.filter": {
        "title": "Show or hide calendars",
        "short_text": (
            "Click a colored filter chip to hide or show that guild or calendar. Your picks are saved on this device."
        ),
        "article_slug": "community-calendar",
        "anchor": "calendar-filter",
        "page": _on("hub_community_calendar", "hide a calendar", "show a calendar", "filter", "toggle"),
    },
    "event.propose": {
        "title": "Propose an event",
        "short_text": (
            "Any member can propose an event for the Calendar. A guild lead or admin reviews it before it publishes."
        ),
        "article_slug": "propose-an-event",
        "anchor": "event-propose",
        "page": _on("hub_community_calendar", "suggest an event", "host an event", "add an event", "submit an event"),
    },
    "announcement.propose": {
        "title": "Suggest an announcement",
        "short_text": (
            "Anyone can suggest an announcement for a guild. "
            "A guild lead or admin approves it before it appears on the guild page."
        ),
        "article_slug": "announcements",
        "anchor": "announcement-propose",
    },
    "directory.visibility": {
        "title": "Your directory card",
        "short_text": (
            "Set your whole listing to Public or Hidden, then toggle each field on your card. "
            "Anything hidden stays private to staff."
        ),
        "article_slug": "member-directory",
        "anchor": "directory-visibility",
        "page": _on("hub_member_directory", "privacy", "profile card", "hide me", "listed"),
    },
    "teach.submit-for-review": {
        "title": "Submit a class for review",
        "short_text": (
            "Submitting sends your draft to its guild lead, or to an admin when the class has no guild lead. "
            "It publishes once that reviewer approves."
        ),
        "article_slug": "become-an-instructor",
        "anchor": "teach-submit-for-review",
        "page": _teaching("classes:teach_class_create", "submit", "review", "publish", "approval"),
    },
    "teach.email-students": {
        "title": "Email your students",
        "short_text": (
            "Tick students on the Registrations tab, write your message, and send. "
            "You can only email people registered for your own classes."
        ),
        "article_slug": "run-your-class",
        "anchor": "teach-email-students",
    },
    "teach.duplicate-run": {
        "title": "Offer a class on new dates",
        "short_text": (
            "One click copies your class as a new draft that opens on its Dates & Price step. "
            "Add the new group's dates, then submit it for review."
        ),
        "article_slug": "run-your-class",
        "anchor": "teach-duplicate-run",
    },
    "admin.invite-member": {
        "title": "Invite a member",
        "short_text": (
            "Emails a signup link that expires in 14 days. Resend or revoke any un-accepted invite "
            "from the panel on Manage Members."
        ),
        "article_slug": "members-and-invites",
        "anchor": "admin-invite-member",
        "page": _on("hub_admin_members", "invite", "add a member", "new account", "onboard", audiences=("admins",)),
    },
    "admin.email-aliases": {
        "title": "Manage sign-in emails",
        "short_text": (
            "Add, verify, or remove the addresses a person can sign in with. "
            "Any verified address works with the emailed sign-in code."
        ),
        "article_slug": "members-and-invites",
        "anchor": "admin-email-aliases",
    },
    "admin.review-queue": {
        "title": "The class review queue",
        "short_text": (
            "Classes waiting on review. The guild lead's gate (when there is one) comes before yours; "
            "a class publishes only when every gate approves."
        ),
        "article_slug": "reviewing-classes-admin",
        "anchor": "admin-review-queue",
        "page": _on(
            "classes:admin_overview", "approve classes", "pending classes", "review", "queue", audiences=("admins",)
        ),
    },
    "admin.refund-registration": {
        "title": "Mark a registration refunded",
        "short_text": (
            "Frees the spot, promotes the waitlist, and records the refund. It moves no money: "
            "issue the actual refund in the Stripe dashboard."
        ),
        "article_slug": "reviewing-classes-admin",
        "anchor": "admin-refund-registration",
    },
    "voting.take-snapshot": {
        "title": "Take a funding snapshot",
        "short_text": (
            "Freezes the live vote state into an immutable record. Analyzer filters do not apply; "
            "the commit always captures everything."
        ),
        "article_slug": "voting-admin",
        "anchor": "voting-take-snapshot",
    },
    "voting.send-results": {
        "title": "Send the results email",
        "short_text": (
            "Draft results email opens the month's results in Email Members for you to check and send "
            "to everyone and Discord, once per snapshot. The month-end auto-snapshot never sends it."
        ),
        "article_slug": "voting-admin",
        "anchor": "voting-send-results",
    },
    "voting.settings": {
        "title": "Voting settings",
        "short_text": (
            "Reminder timing, the pool floor, and the on/off switches for reminders and the "
            "automatic month-end snapshot."
        ),
        "article_slug": "voting-admin",
        "anchor": "voting-settings",
    },
    "guild.edit-page": {
        "title": "Edit your guild page",
        "short_text": (
            "Leads, staff, and admins edit a guild page from the Guild Settings button. "
            "Each tab saves with its own button, so save before you switch."
        ),
        "article_slug": "your-guild-page",
        "anchor": "guild-edit-page",
        "page": _guild_settings(None, "about", "description", "guild name", "edit guild"),
    },
    "guild.photo-gallery": {
        "title": "Guild photo gallery",
        "short_text": (
            "Up to 10 photos on the Images tab. They save the moment you upload; "
            "drag to reorder and add alt text so everyone can follow along."
        ),
        "article_slug": "your-guild-page",
        "anchor": "guild-photo-gallery",
        "page": _guild_settings("images", "photos", "pictures", "gallery", "upload"),
    },
    "guild.staff-authority": {
        "title": "Staff share full authority",
        "short_text": (
            "Every staff role, preset or custom, carries the full authority of the guild lead. "
            "Titles are labels, not permission tiers."
        ),
        "article_slug": "guild-staff-roles",
        "anchor": "guild-staff-authority",
    },
    "orientation.recurring-hours": {
        "title": "Recurring orientation hours",
        "short_text": (
            "Weekly windows that turn into bookable slots automatically. Saving regenerates "
            "slots right away; a nightly job keeps future weeks open."
        ),
        "article_slug": "running-orientations",
        "anchor": "orientation-recurring-hours",
    },
    "orientation.how-members-book": {
        "title": "How members book",
        "short_text": (
            "Fixed start times turn these hours into slots with seats. Any time in the window opens the "
            "whole span: a member picks an orientation and any 15 minute start that fits, one person at a time."
        ),
        "article_slug": "running-orientations",
        "anchor": "orientation-recurring-hours",
    },
    "orientation.respond-requests": {
        "title": "Respond to a request",
        "short_text": (
            "A request stays pending until a lead or staff member confirms it. Confirm or "
            "decline from the app or the email links; the member is emailed either way."
        ),
        "article_slug": "running-orientations",
        "anchor": "orientation-respond-requests",
    },
    "orientation.dashboard": {
        "title": "Orientation bookings",
        "short_text": (
            "Your bookings, or for leads, staff and admins every booking you run. Filter, export CSV, "
            "add a member to a slot, and confirm, mark oriented or refund from each row's menu."
        ),
        "article_slug": "running-orientations",
        "anchor": "orientation-dashboard",
        "page": _on(
            "hub_orientations",
            "bookings",
            "who booked",
            "attendance",
            "training",
            audiences=("guild-staff", "equipment-managers"),
            query={"view": "bookings"},
        ),
    },
    "announcements.compose": {
        "title": "Email Members",
        "short_text": (
            "Write the message, preview the email, pick the Discord channel. "
            "Everyone in the audience always sees it in the app."
        ),
        "article_slug": "guild-announcements",
        "anchor": "announcements-compose",
        "page": _on(
            "hub_compose", "email", "newsletter", "message members", "send", audiences=_SENDERS, requires="composer"
        ),
    },
    "announcements.new": {
        "title": "Start a new email",
        "short_text": (
            "Opens Email Members. Press Save draft there to keep it on the Drafts tab until someone sends it."
        ),
        "article_slug": "announcement-composer",
        "anchor": "composer-drafts",
        "page": _on(
            "hub_announcements",
            "new email",
            "compose",
            "write",
            "announcement",
            audiences=_SENDERS,
            requires="composer",
        ),
    },
    "guild.events": {
        "title": "Guild events",
        "short_text": (
            "Events you add publish straight to the Calendar and your guild "
            "calendar; no approval step. Members get a heads-up in the app."
        ),
        "article_slug": "guild-events-hours-notes",
        "anchor": "guild-events",
        "page": _guild_settings("events", "guild event", "calendar", "add an event", "meetup"),
    },
    "guild.studio-hours": {
        "title": "Studio hours",
        "short_text": (
            "Weekly windows when someone is around, shown on your guild page. "
            "Ambient only: saving them never announces or pings anyone."
        ),
        "article_slug": "guild-events-hours-notes",
        "anchor": "guild-studio-hours",
        "page": _guild_settings("studio_hours", "open hours", "open studio", "schedule", "hours"),
    },
    "guild.meeting-notes": {
        "title": "Meeting notes",
        "short_text": (
            "Post agendas and recaps with attachments so members can catch up. "
            "Add, edit, and delete them from the Meeting Notes tab."
        ),
        "article_slug": "guild-events-hours-notes",
        "anchor": "guild-meeting-notes",
        "page": _guild_settings("meeting_notes", "minutes", "notes", "meeting", "agenda"),
    },
    "guild.approve-classes": {
        "title": "Approve guild classes",
        "short_text": (
            "Classes in your guild's categories wait on your review. Approving publishes the "
            "class right away; no admin reviews it after you."
        ),
        "article_slug": "approving-classes",
        "anchor": "guild-approve-classes",
        "page": _guild_settings(None, "review classes", "approve", "pending classes", "class review"),
    },
    # ── Annotation-only keys (Spec B / Info View §6.8) ──────────────────────
    # Stamped as data-help-key targets before their article sections exist;
    # article_slug=None per §5.1(c), so url_for degrades to /help/.
    "voting.results-history": {
        "title": "Past results",
        "short_text": (
            "Every month's locked-in results live here. Open any month to see the final "
            "standings and how the funding split landed."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_guild_voting", "past results", "history", "previous months", "funding results"),
    },
    "guild.staff-roster": {
        "title": "Who runs this guild",
        "short_text": (
            "The guild lead and staff who keep this guild running. Click the lead's name to see their contact card."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild(None, "leads", "officers", "who runs", "staff", "contacts"),
    },
    "guild.faq": {
        "title": "Guild FAQ",
        "short_text": (
            "Answers from the guild itself — house rules, tools, and how things work in this "
            "shop. Guild leads keep this list up to date."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild(None, "questions", "faq", "rules", "help"),
    },
    "guild.manage-faq": {
        "title": "Edit the FAQ",
        "short_text": (
            "The questions and answers members see on your guild page. Each answer can embed "
            "a video or attach one document. Save with the Save FAQ button."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("content", "faq", "questions", "answers", "edit faq"),
    },
    "guild.manage-links": {
        "title": "Edit guild links",
        "short_text": (
            "Links shown on your guild page — your site, docs, sign-up sheets. Add or remove rows, then hit Save Links."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("links", "links", "website", "social", "urls"),
    },
    "guild.contact-emails": {
        "title": "Custom mailing-list addresses",
        "short_text": (
            "Extra, non-member addresses that also get the emails you send this guild: "
            "a booster, a partner org, your own inbox."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("announcements", "mailing list address", "email alias", "contact email", "reply to"),
    },
    "teach.review-pipeline": {
        "title": "Needs your attention",
        "short_text": (
            "Drafts you haven't submitted yet, plus classes waiting on review. Finish a "
            "draft and submit it to send it to its reviewers."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_overview", "needs attention", "review status", "pending", "feedback"),
    },
    "teach.class-messages": {
        "title": "Messages",
        "short_text": (
            "Write to the other side of this class's review. Instructors can write any time without "
            "resubmitting, and every decision note shows here too."
        ),
        "article_slug": "become-an-instructor",
        "anchor": "teach-class-messages",
        "page": _teaching(
            "classes:teach_class_detail",
            "messages",
            "comments",
            "reviewer notes",
            "conversation",
            url_kwargs=_a_taught_class,
        ),
    },
    "teach.money-split": {
        "title": "Where the money goes",
        "short_text": (
            "How a class splits between you, Past Lives and your guild. The shares are the same for every class."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("classes:teach_why", "pay", "earnings", "revenue split", "how much", "money"),
    },
    "teach.waitlists": {
        "title": "Class waitlists",
        "short_text": (
            "Sold-out classes collect a waitlist. When a spot opens, the next person in "
            "line is emailed a link to claim it automatically."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_overview", "waitlist", "full class", "waiting list", "sold out"),
    },
    "teach.class-schedule": {
        "title": "Dates & sessions",
        "short_text": (
            "Add one date for a one-off class, or every date in a series — students sign up once for all of them."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_class_create", "dates", "sessions", "times", "schedule"),
    },
    "teach.class-pricing": {
        "title": "Pricing & discounts",
        "short_text": (
            "Set the full price here. Put the class on sale later from Manage Class. "
            "Students type any discount code at checkout."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_class_create", "price", "cost", "discount", "fee", "member price"),
    },
    "settings.profile": {
        "title": "Your member profile",
        "short_text": (
            "What other members see about you in the directory. Every field has its own "
            "show/hide eye — you control what appears."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("profile", "bio", "name", "photo", "about me", "pronouns"),
    },
    "settings.contact-methods": {
        "title": "Contact methods",
        "short_text": (
            "Other ways to reach you — a website, Instagram, a booking email. You pick where each one shows."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("profile", "website", "social", "instagram", "links", "contact"),
    },
    "settings.skills": {
        "title": "Your skills",
        "short_text": (
            "List what you make and do. Members can search the directory by skill, so this is how people find you."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("profile", "skills", "expertise", "experience", "what I know"),
    },
    "settings.your-guilds": {
        "title": "Your guild updates",
        "short_text": (
            "Choose which guilds you get updates from. Flip one off to stop — your orientation history stays."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("guilds", "follow a guild", "join a guild", "leave a guild", "guild emails", "guild updates"),
    },
    "settings.email-addresses": {
        "title": "Your sign-in emails",
        "short_text": (
            "Every address you can sign in with. Add one, verify it, and set your primary — "
            "login codes work with any verified address."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("account", "email", "sign in email", "login email", "add an email", "primary email"),
    },
    "settings.notifications": {
        "title": "Notification preferences",
        "short_text": (
            "Choose which emails and push notifications you get. Turning something off here "
            "stops just that kind of message, nothing else."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _settings("notifications", "unsubscribe", "stop emails", "turn off emails", "alerts", "push"),
    },
    # ── Annotation-only keys (Spec C / guided tours §7) ─────────────────────
    # Stamped as tour step targets per §5.1(c); article_slug=None until their
    # article sections exist, so url_for degrades to /help/.
    "nav.sidebar": {
        "title": "The sidebar",
        "short_text": (
            "The sidebar gets you everywhere: guilds, classes, the calendar, your settings. "
            "On a phone, the menu button opens it."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "menu", "navigation", "sidebar"),
    },
    "nav.guilds": {
        "title": "Guilds in the sidebar",
        "short_text": (
            "Every guild has its own page. Open one to see meetings, orientations, and how to follow "
            "its updates — this section collapses if you want it out of the way."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "guild list", "my guilds", "menu"),
    },
    "nav.calendar": {
        "title": "Calendar",
        "short_text": (
            "Classes, guild meetups, and events all land on one calendar. Filter it, open any event, "
            "or subscribe from your own calendar app."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "events", "calendar", "menu"),
    },
    "nav.help": {
        "title": "The Help page",
        "short_text": ("Short guides to how the makerspace and this app work, plus who to contact and the FAQ."),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "help", "support", "guides", "how to"),
    },
    "nav.wiki": {
        "title": "The Wiki",
        "short_text": (
            "How the space, the machines, and the materials actually work, written by members. "
            "Anyone can add a photo, drop in a tip, or write a whole page."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "wiki", "docs", "pages", "menu"),
    },
    "nav.orientations": {
        "title": "Orientations",
        "short_text": (
            "Every orientation you can sign up for, guild and equipment alike, with its next times. "
            "Book one here and the card shows where your booking stands."
        ),
        "article_slug": "getting-oriented",
        "anchor": "orientation-orientations-page",
    },
    "nav.knowledge-base": {
        "title": "The Knowledge Base",
        "short_text": (
            "Past Lives' policies, handbooks and governance documents, kept by the board. "
            "Opens signed in as you — what you can read follows your role here."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "knowledge base", "kb", "docs", "manuals"),
    },
    "home.get-started": {
        "title": "Your Get started list",
        "short_text": (
            "A short checklist to finish setting up — profile, photo, first guild. "
            "It disappears on its own when you're done."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_home", "onboarding", "checklist", "new member", "first steps", "getting started"),
    },
    "guild.edit-tabs": {
        "title": "Guild settings tabs",
        "short_text": (
            "Each tab covers one job of running your guild. Basic Information is your public page; "
            "every other tab saves on its own."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(None, "guild settings", "tabs", "sections"),
    },
    "guild.run-orientations": {
        "title": "Orientations tab",
        "short_text": (
            "Set your orientation hours and open slots here. Bookings land on the Orientations "
            "dashboard, where you confirm them and mark them done."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(None, "orientations", "training", "sign off", "run orientations"),
    },
    # The guild staff walkthroughs (#1076): one key per stop that had none.
    "guild.cubbies-settings": {
        "title": "Cubbies",
        "short_text": "Turn on the Cubbies tab to show members your shelves and which cubbies are open.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("cubbies", "cubby", "shelf", "storage", "locker", "rent"),
    },
    "guild.cubbies-manage": {
        "title": "Build shelves and set prices",
        "short_text": "Build your shelves, place each cubby and set what it costs a month.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("cubbies", "cubby price", "build shelves", "storage rental", "shelves"),
    },
    "guild.reservations-settings": {
        "title": "Reservations tab",
        "short_text": "Show your guild's reservable rooms, spaces and tools on the guild page.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("reservations", "reserve", "equipment booking", "tool reservation", "booking rules"),
    },
    "guild.reservable-items": {
        "title": "Reservable items",
        "short_text": "Everything members can reserve from your guild. Open an item to set its hours, managers and photos.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("reservations", "equipment", "tools", "machines", "reservable"),
    },
    "guild.mailing-list": {
        "title": "Your mailing list",
        "short_text": "Members join your list automatically, and you can add custom addresses. Everyone on it gets your guild's emails.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("announcements", "mailing list", "followers", "subscribers", "email list"),
    },
    "orientation.booking-settings": {
        "title": "Orientation booking",
        "short_text": "Turn booking on, allow custom time requests and set how much notice members must give.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(
            None, "booking rules", "custom times", "notice", "training", url_name="hub_guild_orientations"
        ),
    },
    "orientation.types": {
        "title": "Your orientations",
        "short_text": "Each orientation your guild gives, with its length, seats and price.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(
            None, "orientation types", "training", "price", "sign off", url_name="hub_guild_orientations"
        ),
    },
    "orientation.schedule": {
        "title": "Orientation schedule",
        "short_text": "Who on staff gives orientations and when. Members book from these hours.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(
            None, "hours", "times", "schedule", "recurring", "availability", url_name="hub_guild_orientations"
        ),
    },
    "guild.announcements": {
        "title": "Email Members tab",
        "short_text": (
            "Email your members, manage your mailing list, and review announcements members propose. "
            "Nothing posts until you approve it."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("announcements", "email members", "guild email", "newsletter", "announcement"),
    },
    "teach.roster": {
        "title": "Your classes and rosters",
        "short_text": ("Click any class to see who signed up, manage the waitlist, and email your registrants."),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_overview", "roster", "students", "attendees", "sign ups"),
    },
    # ── Annotation-only keys (auto-navigating guided tours) ─────────────────
    # Tour step targets on the demo path; article_slug=None until a section
    # exists, so url_for degrades to /help/.
    "catalog.filter": {
        "title": "Filter the catalog",
        "short_text": ("Every class lives here. Filter by guild or date, then open one to see the details."),
        "article_slug": None,
        "anchor": None,
        "page": _on("classes:public_list", "filter", "category", "search classes", "find a class"),
    },
    "catalog.class-card": {
        "title": "A class card",
        "short_text": "Each card is a class. Click it to read what you will make and to sign up.",
        "article_slug": None,
        "anchor": None,
        "page": _on("classes:public_list", "class card", "price", "dates", "spots left"),
    },
    "spaces.map": {
        "title": "The spaces map",
        "short_text": (
            "Studios, storage, parking, and desks live on this map. Click any open space to ask about renting it."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on("hub_spaces", "map", "studios", "floor plan", "where is", "layout"),
    },
    "teach.class-basics": {
        "title": "Title and description",
        "short_text": "Give your class a clear title and describe what members will make and learn.",
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_class_create", "title", "description", "class name", "what you teach"),
    },
    "teach.class-gallery": {
        "title": "Class photos",
        "short_text": (
            "Photos of the finished project fill seats. The first is the cover on your class page; Make cover picks it. "
            "Set focus keeps the part that matters in frame."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching("classes:teach_class_create", "photos", "images", "pictures", "gallery"),
    },
    "teach.roster-table": {
        "title": "Your class roster",
        "short_text": "Everyone who signed up. Open a person's menu to remove them and a seat frees up.",
        "article_slug": None,
        "anchor": None,
        "page": _teaching(
            "classes:teach_class_registrations", "roster", "students", "attendees", "export", url_kwargs=_a_taught_class
        ),
    },
    "teach.roster-waitlist": {
        "title": "The waitlist",
        "short_text": "Promote someone from the waitlist and they take the open seat and get a confirmation.",
        "article_slug": None,
        "anchor": None,
        "page": _teaching(
            "classes:teach_class_waitlist", "waitlist", "waiting list", "full class", url_kwargs=_a_taught_class
        ),
    },
    "guild.welcome-email": {
        "title": "The welcome email",
        "short_text": (
            "The welcome email new members get when they join your guild. Leave the subject and body blank to send the standard welcome."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings("welcome_email", "welcome email", "new follower", "greeting", "automatic email"),
    },
    "guild.wishlist": {
        "title": "Your guild wishlist",
        "short_text": (
            "List the tools and supplies your guild wants. Add a donate link and members get a Donate button too."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(None, "wishlist", "donations", "needs", "supplies"),
    },
    "admin.refunds": {
        "title": "Payments and refunds",
        "short_text": "Every charge is here. Open its ... menu to issue a refund; the member gets it back and a receipt.",
        "article_slug": None,
        "anchor": None,
        "page": _on(
            "billing_admin_dashboard",
            "refund",
            "payments",
            "charges",
            "stripe",
            "money back",
            audiences=("admins",),
            query={"tab": "payments"},
            requires="refund-authority",
        ),
    },
    "admin.discount-codes": {
        "title": "Discount codes",
        "short_text": "Create discount codes for a class or a promotion, with usage limits and an expiry date, and review the codes instructors request.",
        "article_slug": None,
        "anchor": None,
        "page": _on("classes:admin_discount_codes", "discount", "promo code", "coupon", "sale", audiences=("admins",)),
    },
    "admin.reconciliation": {
        "title": "Reconciliation",
        "short_text": "Breaks down what each guild, instructor, and orientor is owed so you can reconcile payouts.",
        "article_slug": None,
        "anchor": None,
        "page": _on(
            "billing_admin_reports",
            "reconcile",
            "payouts",
            "accounting",
            "reports",
            audiences=("admins",),
            requires="reconciliation",
        ),
    },
    "teach.class-overview": {
        "title": "Your class home base",
        "short_text": (
            "Everything about one class in one place: who is instructing, the price, seats filled, and every session date."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching(
            "classes:teach_class_detail", "class page", "home base", "overview", "my class", url_kwargs=_a_taught_class
        ),
    },
    "teach.class-qr": {
        "title": "Flyer and QR code",
        "short_text": (
            "Once your class is published, open a printable one page flyer or download a QR code that links "
            "straight to your class sign up page."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _teaching(
            "classes:teach_class_edit", "qr", "flyer", "poster", "print", "share", url_kwargs=_a_taught_class
        ),
    },
    "guild.thankyou-email": {
        "title": "Orientation thank you email",
        "short_text": "The note that goes out after someone finishes their orientation. Turn it on and make it your own.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(
            None, "thank you email", "after orientation", "follow up email", url_name="hub_guild_orientations"
        ),
    },
    "guild.qr-codes": {
        "title": "Guild flyer and QR",
        "short_text": "Print a flyer or download a QR code that points people at your guild page. Great for the studio wall.",
        "article_slug": None,
        "anchor": None,
        "page": _guild_settings(None, "qr", "flyer", "poster", "print", "share"),
    },
    "admin.event-review": {
        "title": "Event approvals",
        "short_text": "Member proposed events wait here. Review the details, then approve to publish or send it back with a note.",
        "article_slug": None,
        "anchor": None,
        "page": _on(
            "hub_event_review_queue",
            "approve events",
            "pending events",
            "proposals",
            "event review",
            audiences=("guild-staff",),
            requires="event-reviewer",
        ),
    },
    "admin.activity": {
        "title": "Site activity",
        "short_text": "A running feed of what is happening across the site: sign ups, bookings, approvals, and more.",
        "article_slug": None,
        "anchor": None,
        "page": _on("manage_activity", "activity", "audit log", "history", "changes", audiences=("admins",)),
    },
    "admin.tools-grid": {
        "title": "Your admin tools",
        "short_text": (
            "Every staff and leadership tool you can reach, in four groups: Admin, Webmaster, your guild and "
            "Classes, each A to Z. Cards you cannot use are hidden, and so is a group with none."
        ),
        "article_slug": None,
        "anchor": None,
        "page": _on(
            "hub_admin_tools", "admin", "tools", "staff tools", "management", audiences=("admins", "guild-staff")
        ),
    },
    # The Sell Your Work walkthrough's stops (#1579), one key per control it points at.
    "sell.new-piece": {
        "title": "New Piece",
        "short_text": "List a piece you made to sell from the shelf. Every piece you list shows on this page.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:pieces", "list a piece", "new piece", "sell", "my pieces"),
    },
    "sell.photos": {
        "title": "Piece photos",
        "short_text": "Add one or more photos of the piece. The first one is the cover shoppers see.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:new", "photo", "picture", "cover", "image"),
    },
    "sell.details": {
        "title": "Title and description",
        "short_text": "Name the piece and describe it for shoppers. They read this after they scan its label.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:new", "title", "description", "name the piece"),
    },
    "sell.price": {
        "title": "Price and what you get",
        "short_text": "Set your price before card fees. The lowest price is $1. The line under it shows the shelf price shoppers pay and your share.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:new", "price", "take home", "fees", "what you get"),
    },
    "sell.co-artists": {
        "title": "Co-artists and shares",
        "short_text": "Add members who made the piece with you and split each sale between you, adding up to 100%.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:new", "co-artist", "share", "split", "collaborator"),
    },
    "sell.save": {
        "title": "Post or save a draft",
        "short_text": "Post puts the piece on sale. Save Draft keeps it hidden until you post it from the ... menu.",
        "article_slug": None,
        "anchor": None,
        "page": _selling("sell:new", "save", "post", "draft", "list it", "publish piece"),
    },
}

#: The keys no template stamps on a control (tour steps and articles only), so search has no page to open
#: for them (#1477). ``tests/core/search_coverage_spec.py`` holds this to the templates: every other key
#: has a ``page``, so a new key stamped on a page without one fails there.
NO_PAGE = frozenset(
    {
        "admin.email-aliases",
        "admin.refund-registration",
        "announcement.propose",
        "class.join-waitlist",
        "class.manage-registration",
        "guild.staff-authority",
        "home.dashboard",
        "nav.orientations",
        "orientation.how-members-book",
        "orientation.recurring-hours",
        "orientation.respond-requests",
        "teach.duplicate-run",
        "teach.email-students",
        "voting.monthly-cycle",
        "voting.send-results",
        "voting.settings",
        "voting.take-snapshot",
    }
)

# THE key regex — Specs B/C import this instead of restating their own.
KEY_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*\.[a-z0-9]+(?:-[a-z0-9]+)*$")


def entry(key: str) -> HelpKeyEntry:
    """Return the registry entry for ``key``. Unknown key raises ``KeyError`` (fail loudly)."""
    return HELP_KEYS[key]


def url_for(key: str) -> str:
    """Resolve ``key`` to the URL a "Learn more" link should point at.

    Returns the article's canonical URL plus ``#anchor`` when the article exists
    and is published. Falls back to ``/help/`` for annotation-only entries
    (``article_slug is None``) and for entries whose article isn't seeded or
    published yet (§5.1's no-deadlock rule) — resolved lazily at call time.
    """
    key_entry = entry(key)
    article_slug = key_entry["article_slug"]
    if article_slug is None:
        return "/help/"
    # Lazy import: core must not import membership at module load (circular-import guard).
    from membership.models import WikiArticle

    article = WikiArticle.objects.published().filter(slug=article_slug).select_related("category").first()
    if article is None:
        return "/help/"
    return f"{article.get_absolute_url()}#{key_entry['anchor']}"
