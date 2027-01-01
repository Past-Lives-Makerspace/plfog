"""Default notification copy + documented merge fields (design §2.3, Decision 6).

This module is the **code-side seed** for the DB-backed copy catalogue. It owns,
per event:

* **default copy** per channel (``subject`` / ``body_text`` / ``body_html``) written
  with documented ``{{ merge_field }}`` placeholders;
* the **documented placeholder set** each event exposes (the only names the
  constrained renderer will substitute — see :mod:`core.events.rendering`);
* a **sample context** used to drive the admin live preview;
* a human **audience description** (resolved from the event's recipient resolver)
  for the catalogue.

The DB is the source of truth at send time; this module only *seeds* it (via the
``seed_notification_templates`` command) and only re-seeds rows the copy team has
not overridden. Nothing here is consumed by the existing senders — only the new
:func:`core.events.emit.emit` path reads the seeded copy.

Design choice — **defaults are generated, then selectively curated.** Every
registered event gets a serviceable default derived from its ``label`` /
``description`` so the catalogue is exhaustive on day one; the events with a richer
documented placeholder vocabulary (registrations, tabs, orientations, the new
voting/release/announcement emails) carry hand-authored copy in :data:`_CURATED`.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from django.utils.safestring import mark_safe

from core.events.registry import Channel, EventType, Recipients, all_events, get_event

# Channels that carry authored copy; rows are seeded for these three. Discord copy is
# authored greeting-free (a broadcast embed has no recipient) — curated entries and the
# generated fallback each carry their own; a curated event without one still falls back
# to its email copy. Scheduled-email reuses the email copy.
COPY_CHANNELS: tuple[Channel, ...] = (Channel.IN_APP, Channel.EMAIL, Channel.DISCORD)


@dataclass(frozen=True)
class ChannelCopy:
    """Default copy for one channel of one event."""

    subject: str = ""
    body_text: str = ""
    body_html: str = ""


@dataclass(frozen=True)
class EventCopy:
    """The seedable copy + documentation for one event.

    Args:
        placeholders: The documented merge-field names this event exposes. The
            constrained renderer substitutes ONLY these; anything else is flagged.
        sample_context: A representative context for the live preview — maps each
            placeholder to an example value.
        channels: Per-channel default copy (subject/body).
    """

    placeholders: tuple[str, ...]
    sample_context: dict[str, str]
    channels: dict[Channel, ChannelCopy] = field(default_factory=dict)

    def copy_for(self, channel: Channel) -> ChannelCopy:
        """Default copy for ``channel``, falling back across related channels.

        Discord and scheduled-email reuse email copy. Push and Discord DMs are
        one-line surfaces rendered from a context that carries no per-recipient
        placeholders, so they prefer the in-app copy (short, greeting-free) —
        the email fallback once put "Hi [missing: member_name]" in a Discord DM.
        Email falls back to in-app copy; in-app falls back to a minimal
        title-only block. This keeps every declared channel seedable without
        authoring near-identical bodies.

        Note: this consults the SEEDED defaults only — an admin-edited in-app
        ``NotificationTemplate`` DB row does not flow through to push/DM, which
        keep rendering the seeded default (same behavior the email fallback had).
        """
        if channel in self.channels:
            return self.channels[channel]
        if channel in (Channel.DISCORD, Channel.SCHEDULED_EMAIL) and Channel.EMAIL in self.channels:
            return self.channels[Channel.EMAIL]
        if channel in (Channel.PUSH, Channel.DISCORD_DM) and Channel.IN_APP in self.channels:
            return self.channels[Channel.IN_APP]
        if Channel.EMAIL in self.channels:
            return self.channels[Channel.EMAIL]
        if Channel.IN_APP in self.channels:
            return self.channels[Channel.IN_APP]
        return ChannelCopy()


# --- Audience descriptions (resolved from the recipient resolver) -------------

_AUDIENCE_DESCRIPTIONS: dict[Recipients, str] = {
    Recipients.FOG_ADMINS: "All FOG admins (site-wide).",
    Recipients.GUILD_LEADERSHIP: "The guild's lead and all of its staff.",
    Recipients.GUILD_LEADERSHIP_OR_ADMINS: (
        "The guild's lead and staff, plus all admins (admins only for site-wide events)."
    ),
    Recipients.CLASS_APPROVERS: "The CMS Administrators (holders only).",
    Recipients.GUILD_LEADERSHIP_OR_CLASS_APPROVERS: (
        "The guild's lead and its Class Reviewers; for a lead-less category, the CMS Administrators (holders only)."
    ),
    Recipients.SPACE_APPROVERS: "The Space & Cubby Administrators (holders only).",
    Recipients.EQUIPMENT_MANAGERS: (
        "The equipment's own managers and its guild's leadership. "
        "Equipment Administrators hear only about equipment nobody manages."
    ),
    Recipients.DISCOUNT_APPROVERS: "The Discount Code Administrators (holders only).",
    Recipients.EVENTS_APPROVERS: "The Calendar Administrators (holders only).",
    Recipients.GUILD_LEADERSHIP_OR_EVENTS_APPROVERS: (
        "The guild's lead and staff; for a site-wide or council proposal, the Calendar Administrators (holders only)."
    ),
    Recipients.BILLING_APPROVERS: "The Billing Administrators (holders only).",
    Recipients.WEBMASTERS: "The Webmasters (holders only).",
    Recipients.REFUND_AUTHORITY: "Everyone who can issue a refund: all FOG admins plus the Refunds holders.",
    Recipients.GUILD_LEAD: "The guild's lead only.",
    Recipients.GUILD_LEAD_OR_CLASS_APPROVERS: (
        "The class's guild lead; for a class with no lead, the CMS Administrators (holders only)."
    ),
    Recipients.GUILD_LEAD_AND_CO_LEADS: "The guild's lead and every Co-Lead (Active members only).",
    Recipients.GUILD_MEMBERS: "Every active member of the guild.",
    Recipients.GUILD_ORIENTERS: "The guild's lead and everyone holding the orientor role.",
    Recipients.GUILD_ORIENTERS_OR_EQUIPMENT_MANAGERS: (
        "The guild's Orientors (for a personal slot, the Orientor booked), else its lead, else "
        "its lead and staff; for an equipment orientation, the equipment's own managers and its "
        "guild's leadership "
        "(the Equipment Administrators only for equipment nobody manages)."
    ),
    Recipients.ORIENTATION_RUNNER: "The staffer who claimed/ran the orientation.",
    Recipients.REGISTRANT: "The member the event is about (the registrant).",
    Recipients.INSTRUCTOR: "The class's instructor.",
    Recipients.CLASS_ROSTER: "Everyone with a confirmed registration for the class.",
    Recipients.NEXT_WAITLISTED: "The next member in line on the waitlist.",
    Recipients.TAB_MEMBER: "The member whose billing tab this concerns.",
    Recipients.INVITEE: "The person being invited (addressed by email; no account yet).",
    Recipients.LEASE_TENANT: "The member holding the space agreement.",
    Recipients.ALL_ACTIVE_MEMBERS: "Every active member.",
    Recipients.ALL_GUILD_LEADS: "Every guild lead and staffer (cross-guild).",
    Recipients.EVENT_AUDIENCE: (
        "Whoever the event's launch announcement reached — the guild's members, all guild leads, "
        "or every active member, by scope."
    ),
    Recipients.ALL_VOTERS: "Every member eligible to vote.",
    Recipients.EVERYONE_WITH_LOGIN: "Everyone with a login (members and past members).",
    Recipients.RELEASE_AUDIENCE: "Everyone with a login, plus all active members and admins.",
    Recipients.SINGLE_USER: "A single specific user.",
    Recipients.WIKI_SCOPE_LEADERSHIP: (
        "The page's guild lead and staff; for a space-wide page, or a guild with nobody on it, the FOG admins."
    ),
    Recipients.WIKI_PAGE_CONTRIBUTORS: "Everyone who has written a version of the page, except the verifier.",
    Recipients.KILN_CREW: "The Ceramics Guild's lead and staff (the kiln crew), except whoever wrote the message.",
    Recipients.TOUR_GUIDES: "The tour's guide; for a tour with no guide, the admins.",
}


def audience_description(event: EventType) -> str:
    """A human, one-line description of who an event reaches (for the catalogue)."""
    return _AUDIENCE_DESCRIPTIONS[event.recipient]


# --- Curated copy for the events with a richer documented vocabulary ----------
#
# Placeholders are the documented per-event merge fields; sample_context drives the
# live preview. Keep the placeholder set and the sample context in lock-step — every
# placeholder used in the copy MUST appear in both (the seed command + a test assert
# this so unknown-variable markers never ship in the defaults).

_CURATED: dict[str, EventCopy] = {
    # --- Member wiki (spec D owns both) ---------------------------------------
    #
    # Neither declares a Discord broadcast channel. A report names a member's mistake and
    # broadcasting it to a guild channel is a punishment nobody asked for; a verification
    # is a private thank-you, not an announcement.
    "wiki.page_reported": EventCopy(
        placeholders=("page_title", "page_url", "reason", "reporter_name", "scope_label", "review_url"),
        sample_context={
            "page_title": "SawStop Table Saw",
            "page_url": "https://pastlives.example/wiki/p/sawstop-table-saw/",
            "reason": "The blade guard step is backwards. You lower it AFTER the fence.",
            "reporter_name": "Dana Kim",
            "scope_label": "Woodworking",
            "review_url": "https://pastlives.example/wiki/review/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ reporter_name }} flagged {{ page_title }}",
                body_text='"{{ reason }}"',
            ),
            Channel.EMAIL: ChannelCopy(
                subject='Someone flagged "{{ page_title }}" on the wiki',
                body_text=(
                    "{{ reporter_name }} reported a problem on {{ page_title }} ({{ scope_label }}):\n\n"
                    '"{{ reason }}"\n\n'
                    "The page is still up and readable. Read it and fix the sentence, add an official "
                    "note, or mark the report reviewed: {{ page_url }}\n\n"
                    "Everything waiting on you is in the review queue: {{ review_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ reporter_name }}</strong> reported a problem on "
                    '<strong><a href="{{ page_url }}">{{ page_title }}</a></strong> '
                    "({{ scope_label }}):</p>"
                    "<p><em>&ldquo;{{ reason }}&rdquo;</em></p>"
                    "<p>The page is still up and readable. Read it and fix the sentence, add an official "
                    "note, or mark the report reviewed.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ page_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read the page</a></p>"
                    '<p style="text-align:center;"><a href="{{ review_url }}">Open the review queue</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "wiki.page_proposed": EventCopy(
        placeholders=("page_title", "page_url", "author_name", "scope_label", "review_url"),
        sample_context={
            "page_title": "Bandsaw Rules",
            "page_url": "https://pastlives.example/wiki/p/bandsaw-rules/",
            "author_name": "Rowan Ellis",
            "scope_label": "Woodworking",
            "review_url": "https://pastlives.example/wiki/review/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} proposed {{ page_title }}",
                body_text="A safety page for {{ scope_label }} is waiting for a read.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject='A safety page is waiting for a read: "{{ page_title }}"',
                body_text=(
                    "{{ author_name }} wrote {{ page_title }} for {{ scope_label }}. Safety pages "
                    "get a second read before they go live, so it is held until somebody publishes "
                    "it or sends it back.\n\n"
                    "Read the draft: {{ page_url }}\n\n"
                    "Everything waiting on you is in the review queue: {{ review_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ author_name }}</strong> wrote "
                    '<strong><a href="{{ page_url }}">{{ page_title }}</a></strong> for '
                    "{{ scope_label }}. Safety pages get a second read before they go live, so it "
                    "is held until somebody publishes it or sends it back.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ page_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read the draft</a></p>"
                    '<p style="text-align:center;"><a href="{{ review_url }}">Open the review queue</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "wiki.page_verified": EventCopy(
        # Exactly the keys spec D fixed for the emit call spec B makes, and no more: an
        # extra documented placeholder B does not pass renders a "[missing: ...]" marker
        # into a member's inbox, so the secondary nudge is prose rather than a link.
        placeholders=("page_title", "page_url", "verifier_name", "verifier_role", "guild_name"),
        sample_context={
            "page_title": "SawStop Table Saw",
            "page_url": "https://pastlives.example/wiki/p/sawstop-table-saw/",
            "verifier_name": "Kate Mizuno",
            "verifier_role": "Woodworking orientor",
            "guild_name": "Woodworking",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ verifier_name }} verified {{ page_title }}",
                body_text="{{ verifier_name }} ({{ verifier_role }}) read your page and stands behind it.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject='{{ verifier_name }} verified your page "{{ page_title }}"',
                body_text=(
                    "{{ verifier_name }}, {{ verifier_role }}, read {{ page_title }} and marked it verified.\n\n"
                    "That means it now carries a green check for every member who opens it, with "
                    "{{ verifier_name }}'s name on it. Thank you for writing it.\n\n"
                    "See your page: {{ page_url }}\n\n"
                    "There is a New Page button at the top of the wiki whenever you want to write "
                    "another one for {{ guild_name }}.\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ verifier_name }}</strong>, {{ verifier_role }}, read "
                    '<strong><a href="{{ page_url }}">{{ page_title }}</a></strong> and marked it verified.</p>'
                    "<p>That means it now carries a green check for every member who opens it, with "
                    "{{ verifier_name }}&rsquo;s name on it. Thank you for writing it.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ page_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See your page</a></p>"
                    "<p>There is a New Page button at the top of the wiki whenever you want to write "
                    "another one for {{ guild_name }}.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # Staff-side notices raised by an instructor's own actions on a live class. Both are
    # per-recipient (no broadcast channel) and addressed to a role, so the copy names the
    # instructor and the class rather than greeting a person.
    "class_cancelled_admin_notice": EventCopy(
        placeholders=("instructor_name", "class_title", "paid_count", "registrations_url"),
        sample_context={
            "instructor_name": "Robin Vale",
            "class_title": "Intro to Lost-Wax Casting",
            "paid_count": "3",
            "registrations_url": "https://pastlives.example/classes/admin/42/registrations/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ instructor_name }} cancelled {{ class_title }}",
                body_text="{{ paid_count }} paid registrations need refunds.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Refunds needed: {{ instructor_name }} cancelled {{ class_title }}",
                body_text=(
                    "{{ instructor_name }} cancelled {{ class_title }}. "
                    "{{ paid_count }} paid registrations need refunds.\n\n"
                    "Everyone registered has already been told. Issue the refunds from the class's "
                    "Registrations tab: {{ registrations_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ instructor_name }}</strong> cancelled <strong>{{ class_title }}</strong>. "
                    "{{ paid_count }} paid registrations need refunds.</p>"
                    "<p>Everyone registered has already been told. Issue the refunds from the class's "
                    "Registrations tab.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ registrations_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Open the Registrations tab</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # class_rescheduled_lead_notice (#1186): the dates of a live class moved. A notice, nothing
    # to decide; the old and new dates are each one line, sessions joined by semicolons.
    "class_rescheduled_lead_notice": EventCopy(
        placeholders=("instructor_name", "class_title", "old_dates", "new_dates", "class_url"),
        sample_context={
            "instructor_name": "Robin Vale",
            "class_title": "Intro to Lost-Wax Casting",
            "old_dates": "Sat, Nov 22, 2026 at 10:00 AM to 12:00 PM",
            "new_dates": "Sun, Nov 23, 2026 at 1:00 PM to 3:00 PM",
            "class_url": "https://pastlives.example/classes/teach/classes/42/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ class_title }} has new dates",
                body_text="{{ instructor_name }} moved it to {{ new_dates }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ class_title }} has new dates",
                body_text=(
                    "{{ instructor_name }} changed the dates of {{ class_title }}. "
                    "Everyone signed up has been emailed the new dates.\n\n"
                    "Was: {{ old_dates }}\n"
                    "Now: {{ new_dates }}\n\n"
                    "The class stays live. Nothing for you to do. See the class: {{ class_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ instructor_name }}</strong> changed the dates of "
                    "<strong>{{ class_title }}</strong>. Everyone signed up has been emailed the new dates.</p>"
                    "<p>Was: {{ old_dates }}<br>Now: <strong>{{ new_dates }}</strong></p>"
                    "<p>The class stays live. Nothing for you to do.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ class_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See the class</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "registration_confirmed": EventCopy(
        placeholders=("member_name", "class_title", "class_starts_at", "class_url"),
        sample_context={
            "member_name": "Robin Vale",
            "class_title": "Intro to Lost-Wax Casting",
            "class_starts_at": "Saturday, July 12 at 1:00 PM",
            "class_url": "https://pastlives.example/classes/blacksmithing-101/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="You're registered for {{ class_title }}",
                body_text="Your spot in {{ class_title }} is confirmed.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You're registered: {{ class_title }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your registration for {{ class_title }} is confirmed. "
                    "It starts {{ class_starts_at }}.\n\n"
                    "Details: {{ class_url }}\n\n"
                    "See you there!\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your registration for <strong>{{ class_title }}</strong> is confirmed. "
                    "It starts {{ class_starts_at }}.</p>"
                    '<p><a href="{{ class_url }}">View the class</a></p>'
                    "<p>See you there!<br>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "class_reminder": EventCopy(
        placeholders=("member_name", "class_title", "class_starts_at", "class_url"),
        sample_context={
            "member_name": "Robin Vale",
            "class_title": "Intro to Lost-Wax Casting",
            "class_starts_at": "tomorrow at 1:00 PM",
            "class_url": "https://pastlives.example/classes/blacksmithing-101/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reminder: {{ class_title }}",
                body_text="{{ class_title }} starts {{ class_starts_at }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Reminder: {{ class_title }} is coming up",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Just a reminder that {{ class_title }} starts {{ class_starts_at }}.\n\n"
                    "Details: {{ class_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Just a reminder that <strong>{{ class_title }}</strong> starts {{ class_starts_at }}.</p>"
                    '<p><a href="{{ class_url }}">View the class</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "class_cancelled": EventCopy(
        placeholders=("member_name", "class_title", "class_starts_at", "classes_url", "reason"),
        sample_context={
            "member_name": "Robin Vale",
            "class_title": "Intro to Lost-Wax Casting",
            "class_starts_at": "Saturday, July 12",
            "classes_url": "https://pastlives.example/classes/",
            "reason": "The instructor is unwell and we could not find another date.",
        },
        channels={
            # The in-app broadcast reaches every active member, so it carries no reason:
            # a reason written for registrants is not for every member's bell.
            Channel.IN_APP: ChannelCopy(
                subject="{{ class_title }} was cancelled",
                body_text="{{ class_title }} on {{ class_starts_at }} has been cancelled.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Cancelled: {{ class_title }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Life happens... and due to rare and unfortunate circumstances, {{ class_title }} "
                    "on {{ class_starts_at }} has been cancelled. Any payment will be refunded in full, "
                    "and we're really sorry for any inconvenience.\n\n"
                    "Reason: {{ reason }}\n\n"
                    "We'd still love to see you in our space. Find another class: {{ classes_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Life happens... and due to rare and unfortunate circumstances, "
                    "<strong>{{ class_title }}</strong> on {{ class_starts_at }} has been cancelled. "
                    "Any payment will be refunded in full, and we're really sorry for any inconvenience.</p>"
                    "<p><strong>Reason:</strong> {{ reason }}</p>"
                    "<p>We'd still love to see you in our space. Click below to find another class.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ classes_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Find a Class</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "tab_charged": EventCopy(
        placeholders=("member_name", "amount", "tab_url"),
        sample_context={
            "member_name": "Robin Vale",
            "amount": "$24.00",
            "tab_url": "https://pastlives.example/tab/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your tab was charged",
                body_text="We charged {{ amount }} to your tab.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Receipt: {{ amount }} charged to your tab",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "We charged {{ amount }} to your tab. View your tab: {{ tab_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>We charged <strong>{{ amount }}</strong> to your tab.</p>"
                    '<p><a href="{{ tab_url }}">View your tab</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "tab_charge_failed": EventCopy(
        placeholders=("member_name", "amount", "tab_url"),
        sample_context={
            "member_name": "Robin Vale",
            "amount": "$24.00",
            "tab_url": "https://pastlives.example/tab/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A charge failed",
                body_text="We couldn't charge {{ amount }} — please update your payment method.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Action needed: a charge failed",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "We couldn't charge {{ amount }} to your tab. Please update your payment "
                    "method: {{ tab_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>We couldn't charge <strong>{{ amount }}</strong> to your tab. "
                    "Please update your payment method.</p>"
                    '<p><a href="{{ tab_url }}">Update payment method</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "tab_entry_added": EventCopy(
        placeholders=("member_name", "description", "amount", "tab_url"),
        sample_context={
            "member_name": "Robin Vale",
            "description": "Bandsaw blade",
            "amount": "$18.00",
            "tab_url": "https://pastlives.example/tab/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Tab entry added",
                body_text="{{ description }} — {{ amount }} was added to your tab.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ amount }} added to your tab",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ description }} — {{ amount }} was added to your tab at Past Lives. "
                    "It will be included in your next monthly charge.\n\n"
                    "See everything on your tab: {{ tab_url }}\n\n"
                    "If this doesn't look right, reply to this email and we'll sort it out.\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p><strong>{{ description }} — {{ amount }}</strong> was added to your tab at Past Lives. "
                    "It will be included in your next monthly charge.</p>"
                    '<p><a href="{{ tab_url }}">See everything on your tab</a></p>'
                    "<p>If this doesn't look right, reply to this email and we'll sort it out.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "tab_approaching_limit": EventCopy(
        placeholders=("member_name", "balance", "limit", "tab_url"),
        sample_context={
            "member_name": "Robin Vale",
            "balance": "$168.00",
            "limit": "$200.00",
            "tab_url": "https://pastlives.example/tab/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your tab is near its limit",
                body_text="Your tab balance is {{ balance }} of {{ limit }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your tab is near its limit ({{ balance }} of {{ limit }})",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your tab balance is {{ balance }} of your {{ limit }} limit. Once you reach the "
                    "limit, your tab locks until it's paid down.\n\n"
                    "Pay down your tab: {{ tab_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your tab balance is <strong>{{ balance }}</strong> of your {{ limit }} limit. "
                    "Once you reach the limit, your tab locks until it's paid down.</p>"
                    '<p><a href="{{ tab_url }}">Pay down your tab</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # Generalized to every refundable payment (class registrations now, orientation
    # bookings via the paid-orientations spec): ``item_title`` is a class title or
    # "Makerspace orientation", and ``registration_url`` carries the source's manage URL.
    "refund_issued": EventCopy(
        placeholders=("member_name", "item_title", "amount", "registration_url"),
        sample_context={
            "member_name": "Robin",
            "item_title": "Intro to Lost-Wax Casting",
            "amount": "$65.00",
            "registration_url": "https://pastlives.example/classes/my/abc123/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Refund issued",
                body_text="Your {{ amount }} for {{ item_title }} has been refunded.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Refund issued for {{ item_title }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "We've refunded {{ amount }} for {{ item_title }}. Refunds typically process "
                    "within 5–10 business days.\n\n"
                    "View your booking: {{ registration_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>We've refunded <strong>{{ amount }}</strong> for {{ item_title }}. Refunds "
                    "typically process within 5–10 business days.</p>"
                    '<p><a href="{{ registration_url }}">View your booking</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # Admin alert for an async refund failure. The payer may already hold a receipt
    # (receipts fire on the succeeded transition, and a late failure can follow it),
    # so the copy says to contact them after retrying.
    "refund_failed": EventCopy(
        placeholders=("payer_name", "item_title", "amount", "failure_reason", "admin_url"),
        sample_context={
            "payer_name": "Robin Vale",
            "item_title": "Intro to Lost-Wax Casting",
            "amount": "$65.00",
            "failure_reason": "The customer's bank could not process this refund.",
            "admin_url": "https://pastlives.example/classes/admin/registrations/42/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A refund failed",
                body_text=(
                    "A {{ amount }} refund to {{ payer_name }} for {{ item_title }} failed. "
                    "Review and retry from the registration page."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A refund failed",
                body_text=(
                    "A refund did not go through and needs a retry.\n\n"
                    "Payer: {{ payer_name }}\n"
                    "Item: {{ item_title }}\n"
                    "Amount: {{ amount }}\n"
                    "Stripe's reason: {{ failure_reason }}\n\n"
                    "They've already received a refund receipt. Contact them after retrying.\n\n"
                    "Review and retry: {{ admin_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    '<p>A <a href="{{ admin_url }}">refund</a> did not go through and needs a retry.</p>'
                    "<p>Payer: {{ payer_name }}<br>"
                    "Item: {{ item_title }}<br>"
                    "Amount: <strong>{{ amount }}</strong><br>"
                    "Stripe's reason: {{ failure_reason }}</p>"
                    "<p>They've already received a refund receipt. Contact them after retrying.</p>"
                    '<p><a href="{{ admin_url }}">Review and retry</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "lease_expiring": EventCopy(
        placeholders=("member_name", "space_name", "end_date"),
        sample_context={
            "member_name": "Robin Vale",
            "space_name": "Studio 4",
            "end_date": "August 21, 2026",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your space agreement is ending",
                body_text="Your space agreement for {{ space_name }} ends on {{ end_date }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your {{ space_name }} agreement ends {{ end_date }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your space agreement for {{ space_name }} ends on {{ end_date }}, about a month from now.\n\n"
                    "If you'd like to renew, reply to this email.\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your space agreement for <strong>{{ space_name }}</strong> ends on {{ end_date }}, "
                    "about a month from now.</p>"
                    "<p>If you'd like to renew, reply to this email.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "orientation_requested": EventCopy(
        placeholders=("member_name", "guild_name", "slot_starts_at", "orientation_url"),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Metal Guild",
            "slot_starts_at": "Friday, July 11 at 6:00 PM",
            "orientation_url": "https://pastlives.example/orientations/7/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Orientation needs a runner",
                body_text="{{ member_name }} requested a {{ guild_name }} orientation for {{ slot_starts_at }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A {{ guild_name }} orientation needs a runner",
                body_text=(
                    "{{ member_name }} requested a {{ guild_name }} orientation for {{ slot_starts_at }}.\n\n"
                    "Claim it: {{ orientation_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p><strong>{{ member_name }}</strong> requested a {{ guild_name }} orientation "
                    "for {{ slot_starts_at }}.</p>"
                    '<p><a href="{{ orientation_url }}">Claim it</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "guild_announcement": EventCopy(
        placeholders=("guild_name", "announcement_title", "announcement_body", "guild_url"),
        sample_context={
            "guild_name": "Metal Guild",
            "announcement_title": "New anvil this Saturday",
            "announcement_body": "We're installing the new anvil — come help and learn.",
            "guild_url": "https://pastlives.example/guilds/3/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ guild_name }}: {{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            # Push is a single tray line: title + the bare announcement text, no email
            # footer/URL (which would otherwise leak in via the EMAIL fallback). The
            # PushAdapter flattens and caps this at send time.
            Channel.PUSH: ChannelCopy(
                subject="{{ guild_name }}: {{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ guild_name }}: {{ announcement_title }}",
                body_text=(
                    "{{ guild_name }} Announcement!\n\n{{ announcement_title }}\n\n{{ announcement_body }}\n\n"
                    "Visit the guild: {{ guild_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ guild_name }} Announcement!</h2>"
                    "<h3>{{ announcement_title }}</h3>"
                    "<p>{{ announcement_body }}</p>"
                    '<p><a href="{{ guild_url }}">Visit {{ guild_name }}</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "site_announcement": EventCopy(
        placeholders=("announcement_title", "announcement_body", "site_url"),
        sample_context={
            "announcement_title": "Holiday hours",
            "announcement_body": "The space is closed July 4th. Back to normal hours July 5th.",
            "site_url": "https://pastlives.example/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            # Push is a single tray line: title + the bare announcement text, no email
            # footer/URL (which would otherwise leak in via the EMAIL fallback). The
            # PushAdapter flattens and caps this at send time.
            Channel.PUSH: ChannelCopy(
                subject="{{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ announcement_title }}",
                body_text="{{ announcement_body }}\n\n{{ site_url }}\n\nPast Lives Makerspace",
                body_html=(
                    "<h2>{{ announcement_title }}</h2>"
                    "<p>{{ announcement_body }}</p>"
                    '<p><a href="{{ site_url }}">Past Lives Makerspace</a></p>'
                ),
            ),
        },
    ),
    "class_announcement": EventCopy(
        placeholders=("class_name", "announcement_title", "announcement_body", "class_url"),
        sample_context={
            "class_name": "Blacksmithing 101",
            "announcement_title": "This week moves to Thursday",
            "announcement_body": "Heads up: this week's session moves to Thursday at 6pm. Same room.",
            "class_url": "https://pastlives.example/classes/blacksmithing-101/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ class_name }}: {{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            # Push is a single tray line: title + the bare announcement text, no email
            # footer/URL (which would otherwise leak in via the EMAIL fallback). The
            # PushAdapter flattens and caps this at send time.
            Channel.PUSH: ChannelCopy(
                subject="{{ class_name }}: {{ announcement_title }}",
                body_text="{{ announcement_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ class_name }}: {{ announcement_title }}",
                body_text=(
                    "{{ class_name }} Announcement!\n\n{{ announcement_title }}\n\n{{ announcement_body }}\n\n"
                    "View the class: {{ class_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ class_name }} Announcement!</h2>"
                    "<h3>{{ announcement_title }}</h3>"
                    "<p>{{ announcement_body }}</p>"
                    '<p><a href="{{ class_url }}">View {{ class_name }}</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # --- Phase 6: net-new events (design §4) ---------------------------------
    "member.invited": EventCopy(
        placeholders=("invitee_email", "signup_url"),
        sample_context={
            "invitee_email": "newcomer@example.com",
            "signup_url": "https://pastlives.example/accounts/signup/?email=newcomer@example.com",
        },
        channels={
            Channel.EMAIL: ChannelCopy(
                subject="You're invited to Past Lives Makerspace",
                body_text=(
                    "You've been invited to join the Past Lives Makerspace Member Portal.\n\n"
                    "Click the link below to create your account:\n\n"
                    "{{ signup_url }}"
                ),
                body_html=(
                    "<p>You've been invited to join the <strong>Past Lives Makerspace</strong> Member Portal.</p>"
                    '<div style="text-align:center; margin:24px 0 0;">'
                    '<a href="{{ signup_url }}" style="display:inline-block; padding:12px 32px; '
                    "background-color:#EEB44B; color:#092E4C; font-size:14px; font-weight:700; "
                    'text-decoration:none; border-radius:6px;">Create your account</a>'
                    "</div>"
                ),
            ),
        },
    ),
    "member.login_invite": EventCopy(
        placeholders=("member_name", "login_url"),
        sample_context={
            "member_name": "Robin Vale",
            "login_url": "https://pastlives.example/accounts/login/code/?email=robin@example.com",
        },
        channels={
            Channel.EMAIL: ChannelCopy(
                subject="Sign in to Past Lives Makerspace",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your Past Lives Makerspace account is ready — now it's time to sign in.\n\n"
                    "Click the link below, and we'll email you a one-time login code:\n\n"
                    "{{ login_url }}\n\n"
                    "See you at the space!\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your <strong>Past Lives Makerspace</strong> account is ready — now it's "
                    "time to sign in.</p>"
                    "<p>Click below, and we'll email you a one-time login code.</p>"
                    '<div style="text-align:center; margin:24px 0 0;">'
                    '<a href="{{ login_url }}" style="display:inline-block; padding:12px 32px; '
                    "background-color:#EEB44B; color:#092E4C; font-size:14px; font-weight:700; "
                    'text-decoration:none; border-radius:6px;">Activate your account</a>'
                    "</div>"
                    '<p style="margin:16px 0 0; font-size:13px; color:#96ACBB;">'
                    "See you at the space! — Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "voting.closing_soon": EventCopy(
        placeholders=(
            "member_name",
            "cycle_label",
            "closes_on",
            "vote_1st",
            "vote_2nd",
            "vote_3rd",
            "turnout_count",
            "pool_display",
            "voting_url",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "cycle_label": "June 2026",
            "closes_on": "June 30, 2026",
            "vote_1st": "Metal Guild",
            "vote_2nd": "Fiber Guild",
            "vote_3rd": "Wood Guild",
            "turnout_count": "24",
            "pool_display": "$1,000",
            "voting_url": "https://pastlives.example/guilds/voting/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Polls closing soon — {{ cycle_label }}",
                body_text="{{ cycle_label }} guild voting closes {{ closes_on }}. Your current vote: {{ vote_1st }}, {{ vote_2nd }}, {{ vote_3rd }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your {{ cycle_label }} guild vote is recorded",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "The {{ cycle_label }} guild funding vote closes on {{ closes_on }}. Here's your ballot:\n\n"
                    "1st: {{ vote_1st }}\n"
                    "2nd: {{ vote_2nd }}\n"
                    "3rd: {{ vote_3rd }}\n\n"
                    "{{ turnout_count }} members have voted so far, and {{ pool_display }} goes to the guilds "
                    "when the month rolls over. Results will be shared in the first week of the month.\n\n"
                    "Change your vote any time before close: {{ voting_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>The {{ cycle_label }} guild funding vote closes on <strong>{{ closes_on }}</strong>. "
                    "Here's your ballot as it stands:</p>"
                    '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                    'style="margin:0 0 20px;border:1px solid #e3e7ec;border-radius:10px;">'
                    '<tr><td style="padding:12px 16px;border-bottom:1px solid #e3e7ec;">'
                    '<span style="display:inline-block;min-width:34px;text-align:center;background-color:#EEB44B;color:#092E4C;font-size:11px;font-weight:700;padding:3px 8px;border-radius:10px;">1st</span>'
                    ' <strong style="color:#092E4C;">{{ vote_1st }}</strong></td></tr>'
                    '<tr><td style="padding:12px 16px;border-bottom:1px solid #e3e7ec;">'
                    '<span style="display:inline-block;min-width:34px;text-align:center;background-color:#B9C7D3;color:#092E4C;font-size:11px;font-weight:700;padding:3px 8px;border-radius:10px;">2nd</span>'
                    ' <strong style="color:#092E4C;">{{ vote_2nd }}</strong></td></tr>'
                    '<tr><td style="padding:12px 16px;">'
                    '<span style="display:inline-block;min-width:34px;text-align:center;background-color:#e3e7ec;color:#092E4C;font-size:11px;font-weight:700;padding:3px 8px;border-radius:10px;">3rd</span>'
                    ' <strong style="color:#092E4C;">{{ vote_3rd }}</strong></td></tr>'
                    "</table>"
                    "<p><strong>{{ turnout_count }}</strong> members have voted so far, and "
                    "<strong>{{ pool_display }}</strong> goes to the guilds when the month rolls over. "
                    "Results will be shared in the first week of the month.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ voting_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Review or change your vote</a></p>"
                ),
            ),
        },
    ),
    "voting.vote_soon": EventCopy(
        placeholders=("member_name", "cycle_label", "closes_on", "turnout_count", "pool_display", "voting_url"),
        sample_context={
            "member_name": "Robin Vale",
            "cycle_label": "June 2026",
            "closes_on": "June 30, 2026",
            "turnout_count": "24",
            "pool_display": "$1,000",
            "voting_url": "https://pastlives.example/guilds/voting/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Vote soon — {{ cycle_label }}",
                body_text="You haven't cast a {{ cycle_label }} guild funding vote yet — voting closes {{ closes_on }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your {{ cycle_label }} guild vote closes {{ closes_on }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You haven't cast a guild funding vote yet for {{ cycle_label }} — voting closes {{ closes_on }}. "
                    "It takes a minute, and it decides how {{ pool_display }} is split between the guilds. "
                    "{{ turnout_count }} members have voted so far.\n\n"
                    "Cast your vote: {{ voting_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>You haven't cast a guild funding vote yet for {{ cycle_label }} — voting closes "
                    "<strong>{{ closes_on }}</strong>. It takes a minute, and it decides how "
                    "<strong>{{ pool_display }}</strong> is split between the guilds. "
                    "<strong>{{ turnout_count }}</strong> members have voted so far.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ voting_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Cast your vote</a></p>"
                ),
            ),
        },
    ),
    "voting.officers_closing_soon": EventCopy(
        placeholders=(
            "cycle_label",
            "closes_on",
            "turnout_count",
            "not_voted_count",
            "pool_display",
            "voting_url",
        ),
        sample_context={
            "cycle_label": "June 2026",
            "closes_on": "June 30, 2026",
            "turnout_count": "24",
            "not_voted_count": "9",
            "pool_display": "$1,000",
            "voting_url": "https://pastlives.example/guilds/voting/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Officer heads-up — {{ cycle_label }} vote closes {{ closes_on }}",
                body_text="{{ turnout_count }} members have voted; {{ not_voted_count }} eligible members haven't yet.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Officer heads-up: the {{ cycle_label }} guild vote closes {{ closes_on }}",
                body_text=(
                    "Hi there,\n\n"
                    "The {{ cycle_label }} guild funding vote closes on {{ closes_on }}.\n\n"
                    "Turnout so far: {{ turnout_count }} members have voted; {{ not_voted_count }} eligible "
                    "members haven't yet. {{ pool_display }} will be split by the final rankings.\n\n"
                    "A quick nudge in your guild channels goes a long way.\n\n"
                    "{{ voting_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi there,</p>"
                    "<p>The {{ cycle_label }} guild funding vote closes on <strong>{{ closes_on }}</strong>.</p>"
                    "<p>Turnout so far: <strong>{{ turnout_count }}</strong> members have voted; "
                    "<strong>{{ not_voted_count }}</strong> eligible members haven't yet. "
                    "<strong>{{ pool_display }}</strong> will be split by the final rankings.</p>"
                    "<p>A quick nudge in your guild channels goes a long way.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ voting_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See the voting page</a></p>"
                ),
            ),
        },
    ),
    "voting.results_published": EventCopy(
        placeholders=(
            "member_name",
            # Optional organizer note shown at the top of the email (blank for a normal
            # automated send; used for a one-off, e.g. a late "sorry this is overdue").
            "intro_note",
            "cycle_label",
            # allocation_summary: plain-text lines for the text body.
            "allocation_summary",
            # allocation_chart: app-built, email-safe HTML bar chart for the HTML body
            # (FundingSnapshot.allocation_chart_html) — a SafeString the renderer injects
            # unescaped. The text body still uses allocation_summary.
            "allocation_chart",
            # ballot_recap: pre-formatted sentence for voters ("You voted — 1st: X, 2nd: Y, 3rd: Z.")
            # Empty string for non-voters so the paragraph renders blank rather than showing
            # "1st: , 2nd: , 3rd: ." with missing values.
            "ballot_recap",
            # vote_1st/2nd/3rd kept for any existing DB-stored NotificationTemplate rows.
            "vote_1st",
            "vote_2nd",
            "vote_3rd",
            "voting_url",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "intro_note": "",
            "cycle_label": "June 2026",
            "allocation_summary": "Metal Guild — $600.00 (45.0%)\nFiber Guild — $400.00 (30.0%)",
            # A two-bar sample so the live copy preview shows the real chart, not escaped
            # tags. The send path builds this from FundingSnapshot.allocation_chart_html.
            "allocation_chart": mark_safe(
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
                "style=\"border-collapse:collapse;margin:8px 0 20px;font-family:'Helvetica Neue',Helvetica,Arial,sans-serif;\">"
                '<tr><td style="padding:0 0 6px;">'
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                '<td align="left" style="color:#F4EFDD;font-size:14px;font-weight:600;padding:0 8px 5px 0;">🥇 Metal Guild</td>'
                '<td align="right" style="color:#EEB44B;font-size:14px;font-weight:700;padding:0 0 5px;white-space:nowrap;">$600.00 &middot; 45.0%</td>'
                "</tr></table>"
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#0a1929;border-radius:5px;">'
                '<tr><td width="100%" style="height:18px;font-size:0;background-color:#EEB44B;background-image:linear-gradient(90deg,#EEB44B,#d4a043);border-radius:5px;">&nbsp;</td></tr></table>'
                "</td></tr>"
                '<tr><td style="padding:0 0 6px;">'
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
                '<td align="left" style="color:#F4EFDD;font-size:14px;font-weight:600;padding:0 8px 5px 0;">🥈 Fiber Guild</td>'
                '<td align="right" style="color:#EEB44B;font-size:14px;font-weight:700;padding:0 0 5px;white-space:nowrap;">$400.00 &middot; 30.0%</td>'
                "</tr></table>"
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#0a1929;border-radius:5px;">'
                '<tr><td width="67%" style="height:18px;font-size:0;background-color:#EEB44B;background-image:linear-gradient(90deg,#EEB44B,#d4a043);border-radius:5px;">&nbsp;</td>'
                '<td style="height:18px;font-size:0;">&nbsp;</td></tr></table>'
                "</td></tr></table>"
            ),
            "ballot_recap": "You voted — 1st: Metal Guild, 2nd: Fiber Guild, 3rd: Wood Guild.",
            "vote_1st": "Metal Guild",
            "vote_2nd": "Fiber Guild",
            "vote_3rd": "Wood Guild",
            "voting_url": "https://pastlives.example/guilds/voting/history/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Funding results are in for {{ cycle_label }}",
                body_text="This cycle's guild allocations have been published.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ cycle_label }} guild funding results",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ intro_note }}\n\n"
                    "The votes for {{ cycle_label }} are counted. Here's how the funding pool was split:\n\n"
                    "{{ allocation_summary }}\n\n"
                    "{{ ballot_recap }}\n\n"
                    "Full breakdown: {{ voting_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>{{ intro_note }}</p>"
                    "<p>The votes for {{ cycle_label }} are counted. Here's how the funding pool was split:</p>"
                    "{{ allocation_chart }}"
                    "<p>{{ ballot_recap }}</p>"
                    '<p><a href="{{ voting_url }}">See the full breakdown</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "voting.results_ready": EventCopy(
        placeholders=("cycle_label", "funding_pool", "votes_cast", "review_url"),
        sample_context={
            "cycle_label": "June 2026",
            "funding_pool": "1000.00",
            "votes_cast": "12",
            "review_url": "https://pastlives.example/manage/voting/history/7/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Results ready to send — {{ cycle_label }}",
                body_text="A {{ cycle_label }} funding snapshot was taken (${{ funding_pool }} pool, {{ votes_cast }} votes). Review and send.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Funding results ready to send — {{ cycle_label }}",
                body_text=(
                    "A funding snapshot for {{ cycle_label }} was taken (${{ funding_pool }} pool, "
                    "{{ votes_cast }} votes). Review the numbers and send results to members:\n\n"
                    "{{ review_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>A funding snapshot for {{ cycle_label }} was taken "
                    "(${{ funding_pool }} pool, {{ votes_cast }} votes).</p>"
                    '<p><a href="{{ review_url }}">Review the numbers and send results to members</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "voting.discord_reminder": EventCopy(
        placeholders=("cycle_label", "closes_on", "turnout_count", "pool_display", "standings_text", "voting_url"),
        sample_context={
            "cycle_label": "June 2026",
            "closes_on": "June 30, 2026",
            "turnout_count": "18",
            "pool_display": "$1,000",
            "standings_text": "🥇 `████████░░` **Metal Guild** — 42 pts\n🥈 `█████░░░░░` **Fiber Guild** — 25 pts",
            "voting_url": "https://pastlives.example/guilds/voting/",
        },
        channels={
            Channel.DISCORD: ChannelCopy(
                subject="Guild funding — {{ cycle_label }}",
                body_text=(
                    "Polls close {{ closes_on }}. Cast or update your picks before then — every vote moves the needle.\n\n"
                    "{{ standings_text }}\n\n"
                    "{{ turnout_count }} vote(s) counted · estimated pool {{ pool_display }}\n\n"
                    "{{ voting_url }}"
                ),
            ),
        },
    ),
    "voting.results_discord": EventCopy(
        placeholders=("cycle_label", "allocation_summary", "voting_url"),
        sample_context={
            "cycle_label": "June 2026",
            "allocation_summary": "Metal Guild — $600.00 (45.0%)\nFiber Guild — $400.00 (30.0%)",
            "voting_url": "https://pastlives.example/guilds/voting/history/",
        },
        channels={
            Channel.DISCORD: ChannelCopy(
                subject="{{ cycle_label }} guild funding results",
                body_text=(
                    "The {{ cycle_label }} funding vote is closed. Here's how the pool was split:\n\n"
                    "{{ allocation_summary }}\n\n"
                    "Full breakdown: {{ voting_url }}"
                ),
            ),
        },
    ),
    "class_review_overdue": EventCopy(
        placeholders=(
            "class_title",
            "instructor_names",
            "guild_name",
            "waiting_on",
            "days_waiting",
            "starts_text",
            "review_url",
        ),
        sample_context={
            "class_title": "Make Two Mugs with Erin",
            "instructor_names": "Erin Horgan Corrales",
            "guild_name": "Ceramics Guild",
            "waiting_on": "Jay Holtman",
            "days_waiting": "15",
            "starts_text": "First session in 23 days",
            "review_url": "https://pastlives.example/classes/admin/666/review/",
        },
        channels={
            Channel.DISCORD: ChannelCopy(
                subject="Class review waiting {{ days_waiting }} days: {{ class_title }}",
                body_text=(
                    "{{ class_title }} by {{ instructor_names }} ({{ guild_name }}) has waited "
                    "{{ days_waiting }} days for {{ waiting_on }}. {{ starts_text }}.\n\n"
                    "Review it: {{ review_url }}"
                ),
            ),
        },
    ),
    "release.published": EventCopy(
        placeholders=("member_name", "version", "release_title", "release_notes", "site_url"),
        sample_context={
            "member_name": "Robin Vale",
            "version": "0.19.9",
            "release_title": "No more double class-reminder emails",
            "release_notes": "• You now get a single class-reminder email instead of two.",
            "site_url": "https://pastlives.example/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A new version is out: {{ release_title }}",
                body_text="Past Lives v{{ version }} — {{ release_title }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="What's new at Past Lives: {{ release_title }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "We just released a new version of the Past Lives app (v{{ version }}): "
                    "{{ release_title }}.\n\n"
                    "{{ release_notes }}\n\n"
                    "Visit Past Lives: {{ site_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>We just released a new version of the Past Lives app "
                    "(v{{ version }}): <strong>{{ release_title }}</strong>.</p>"
                    "<pre>{{ release_notes }}</pre>"
                    '<p><a href="{{ site_url }}">Visit Past Lives</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
            # Discord is a channel broadcast — no recipient to greet, so it gets its
            # own copy instead of inheriting the email greeting via the fallback.
            Channel.DISCORD: ChannelCopy(
                subject="What's new at Past Lives: {{ release_title }}",
                body_text=(
                    "We just released a new version of the Past Lives app (v{{ version }}): "
                    "{{ release_title }}.\n\n{{ release_notes }}\n\n{{ site_url }}"
                ),
            ),
        },
    ),
    "event.guild_published": EventCopy(
        placeholders=("guild_name", "event_title", "when", "location", "event_url"),
        sample_context={
            "guild_name": "Metal Guild",
            "event_title": "Forge Night",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "location": "Main Studio",
            "event_url": "https://pastlives.example/events/5/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="New {{ guild_name }} event: {{ event_title }}",
                body_text="{{ event_title }} — {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="New {{ guild_name }} event: {{ event_title }}",
                body_text=(
                    "{{ event_title }}\n{{ when }}\nWhere: {{ location }}\n\n"
                    "See the event details: {{ event_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ event_title }}</h2>"
                    "<p>{{ guild_name }} · {{ when }}</p>"
                    "<p>Where: {{ location }}</p>"
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.event_published": EventCopy(
        placeholders=("event_title", "when", "location", "event_url"),
        sample_context={
            "event_title": "Monthly Potluck",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "location": "Common Area",
            "event_url": "https://pastlives.example/events/5/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="New event: {{ event_title }}",
                body_text="{{ event_title }} — {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="New event: {{ event_title }}",
                body_text=(
                    "{{ event_title }}\n{{ when }}\nWhere: {{ location }}\n\n"
                    "See the event details: {{ event_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ event_title }}</h2>"
                    "<p>{{ when }}</p>"
                    "<p>Where: {{ location }}</p>"
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.lead_meeting_published": EventCopy(
        placeholders=("event_title", "when", "location", "event_url"),
        sample_context={
            "event_title": "Guild Lead Meeting",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "location": "Classroom",
            "event_url": "https://pastlives.example/events/5/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Guild Lead Meeting: {{ event_title }}",
                body_text="{{ event_title }} — {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Guild Lead Meeting: {{ event_title }}",
                body_text=(
                    "{{ event_title }}\n{{ when }}\nWhere: {{ location }}\n\n"
                    "See the event details: {{ event_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ event_title }}</h2>"
                    "<p>{{ when }}</p>"
                    "<p>Where: {{ location }}</p>"
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.submitted": EventCopy(
        placeholders=("guild_name", "event_title", "when", "proposer_name", "review_url"),
        sample_context={
            "guild_name": "Metal Guild",
            "event_title": "Forge Night",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "proposer_name": "Robin Vale",
            "review_url": "https://pastlives.example/calendar/review/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="New event proposal: {{ event_title }}",
                body_text="{{ proposer_name }} proposed {{ event_title }} ({{ guild_name }}) for {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="New event proposal: {{ event_title }}",
                body_text=(
                    "{{ proposer_name }} proposed a Calendar event that needs a quick review.\n\n"
                    "{{ event_title }}\n{{ guild_name }} · {{ when }}\n\n"
                    "Review it: {{ review_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ proposer_name }} proposed a Calendar event that needs a quick review.</p>"
                    '<p><strong><a href="{{ review_url }}">{{ event_title }}</a></strong><br>'
                    "{{ guild_name }} · {{ when }}</p>"
                    '<p><a href="{{ review_url }}">Review it in the queue</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.approved": EventCopy(
        placeholders=("event_title", "when", "event_url", "outcome"),
        sample_context={
            "event_title": "Forge Night",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "event_url": "https://pastlives.example/events/5/",
            "outcome": "It's now on the Calendar.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your event was approved: {{ event_title }}",
                body_text="{{ event_title }} — {{ when }}. {{ outcome }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your event was approved: {{ event_title }}",
                body_text=(
                    "Good news — your proposed event was approved. {{ outcome }}\n\n"
                    "{{ event_title }}\n{{ when }}\n\n"
                    "See the event details: {{ event_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Good news — your proposed event was approved. {{ outcome }}</p>"
                    '<p><strong><a href="{{ event_url }}">{{ event_title }}</a></strong><br>{{ when }}</p>'
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.changes_requested": EventCopy(
        placeholders=("event_title", "reviewer_notes", "edit_url"),
        sample_context={
            "event_title": "Forge Night",
            "reviewer_notes": "Can you move it a bit later so it doesn't clash with open studio?",
            "edit_url": "https://pastlives.example/calendar/events/propose/5/edit/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Changes requested: {{ event_title }}",
                body_text="A reviewer asked for changes to {{ event_title }}: {{ reviewer_notes }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Changes requested: {{ event_title }}",
                body_text=(
                    "We've reviewed your proposed event, {{ event_title }}, and have a change request:\n\n"
                    "{{ reviewer_notes }}\n\n"
                    "Update and resubmit it: {{ edit_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>We've reviewed your proposed event, "
                    '<strong><a href="{{ edit_url }}">{{ event_title }}</a></strong>, and have a change '
                    "request:</p>"
                    "<p>{{ reviewer_notes }}</p>"
                    '<p><a href="{{ edit_url }}">Update and resubmit your event</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "event.declined": EventCopy(
        placeholders=("event_title", "reviewer_notes", "propose_url"),
        sample_context={
            "event_title": "Forge Night",
            "reviewer_notes": "We already have a similar event that week — thanks for suggesting it!",
            "propose_url": "https://pastlives.example/calendar/events/propose/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Proposal not approved: {{ event_title }}",
                body_text="{{ event_title }} wasn't approved this time: {{ reviewer_notes }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="About your event proposal: {{ event_title }}",
                body_text=(
                    "Thanks for proposing {{ event_title }}. We can't approve the event at this "
                    "time:\n\n{{ reviewer_notes }}\n\n"
                    "You're welcome to propose another event any time: {{ propose_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Thanks for proposing <strong>{{ event_title }}</strong>. We can't approve the "
                    "event at this time:</p>"
                    "<p>{{ reviewer_notes }}</p>"
                    '<p><a href="{{ propose_url }}">Propose another event</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # event.reminder — 7/3/1-day-before nudge. In-app on; email + Discord OFF by default, but
    # the EMAIL copy is authored (Discord inherits it via copy_for) so a channel can flip on
    # later with no new copy. Guild name is deliberately omitted (the key serves both guild and
    # site-wide events, and the renderer can't hide an empty guild for the site-wide case).
    # join_line / join_cta are the linked meeting's "Join meeting" pieces (Meetings §6.6):
    # the constrained renderer has no conditionals, so both arrive PRE-BUILT from
    # membership.events._event_context and are empty strings when no meeting link exists —
    # the guarded CTA without an {% if %}.
    "event.reminder": EventCopy(
        placeholders=("event_title", "days_before", "when", "location", "event_url", "join_line", "join_cta"),
        sample_context={
            "event_title": "Forge Night",
            "days_before": "3",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "location": "Main Studio",
            "event_url": "https://pastlives.example/events/5/",
            "join_line": "Join the meeting: https://meet.example/abc-defg\n",
            "join_cta": mark_safe(  # trusted app-built markup, like the voting chart sample
                '<p style="text-align:center;margin:24px 0 8px;">'
                '<a href="https://meet.example/abc-defg" '
                'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">Join meeting</a></p>'
            ),
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reminder: {{ event_title }} is {{ days_before }} day(s) away",
                body_text="{{ event_title }} is {{ days_before }} day(s) away — {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Reminder: {{ event_title }} is {{ days_before }} day(s) away",
                body_text=(
                    "{{ event_title }} is coming up in {{ days_before }} day(s) — {{ when }}.\n"
                    "Where: {{ location }}\n\n"
                    "{{ join_line }}"
                    "See the event details: {{ event_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<h2>{{ event_title }}</h2>"
                    "<p>Coming up in {{ days_before }} day(s) — {{ when }}</p>"
                    "<p>Where: {{ location }}</p>"
                    "{{ join_cta }}"
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # event.happening_now — a single "starting now" ping. In-app on, email off, Discord ON.
    # Discord posts the EMAIL body (copy_for fallback), so it's authored lead-first (link early)
    # to read well as a one-line channel post AND as an email.
    "event.happening_now": EventCopy(
        placeholders=("event_title", "when", "location", "event_url"),
        sample_context={
            "event_title": "Forge Night",
            "when": "Sat, Jul 12 · 6:00 PM – 8:00 PM",
            "location": "Main Studio",
            "event_url": "https://pastlives.example/events/5/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ event_title }} is starting now",
                body_text="{{ event_title }} is starting now — {{ when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ event_title }} is starting now",
                body_text=(
                    "{{ event_title }} is starting now — {{ when }}.\n"
                    "See the event details: {{ event_url }}\n"
                    "Where: {{ location }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    '<p><strong><a href="{{ event_url }}">{{ event_title }}</a></strong> is starting now — '
                    "{{ when }}.</p>"
                    "<p>Where: {{ location }}</p>"
                    '<p><a href="{{ event_url }}">See the event details</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # orientation.completed — a warm welcome to the guild's members when a newcomer finishes
    # their orientation. The event declares DISCORD only (see the registry), so Discord is the
    # only channel that ships. The IN_APP entry below is kept anyway: ``seedable_rows`` seeds
    # one row per (event x COPY_CHANNELS) whatever the event declares, and this event authors
    # no email copy, so dropping it would leave ``copy_for(IN_APP)`` nothing to fall back to
    # and seed a blank in-app row into the admin catalogue. The Discord body greets the newcomer
    # by first name and ends on a named markdown link to the guild, never a bare URL (#1326). A
    # member with no name greets as "Someone new", and ``comma_first_name`` (", Robin", or blank
    # then) keeps the title from reading "Guild, !". The
    # guild's color, logo and the newcomer's photo ride on the embed, not in this copy.
    "orientation.completed": EventCopy(
        placeholders=("member_name", "first_name", "comma_first_name", "guild_name", "guild_url"),
        sample_context={
            "member_name": "Robin Vale",
            "first_name": "Robin",
            "comma_first_name": ", Robin",
            "guild_name": "Metal Guild",
            "guild_url": "https://pastlives.example/guilds/metal-guild/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Welcome {{ member_name }} to {{ guild_name }}!",
                body_text=(
                    "{{ member_name }} just completed their orientation. "
                    "Say hello and give them a warm welcome to {{ guild_name }}."
                ),
            ),
            Channel.DISCORD: ChannelCopy(
                subject="Welcome to the {{ guild_name }}{{ comma_first_name }}!",
                body_text=(
                    "{{ first_name }} finished their {{ guild_name }} orientation today. "
                    "Say hi next time you see them around the space! 👋\n\n"
                    "[Visit the {{ guild_name }} →]({{ guild_url }})"
                ),
            ),
        },
    ),
    # space.lease_requested — a studio ask landing with the admins. Staff-facing workflow
    # mail: the space code links to the map, the one CTA is the review queue, and the
    # member's own note is surfaced so a reviewer can decide without opening the app.
    "space.lease_requested": EventCopy(
        placeholders=("member_name", "space_code", "price_display", "requester_message", "review_url"),
        sample_context={
            "member_name": "Robin Vale",
            "space_code": "A9",
            "price_display": "$420.00/mo",
            "requester_message": "I'd love the corner light for pottery.",
            "review_url": "https://pastlives.example/info/requests/review/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} wants space {{ space_code }}",
                body_text="{{ member_name }} asked for space {{ space_code }} ({{ price_display }}).",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} wants space {{ space_code }}",
                body_text=(
                    "{{ member_name }} asked for a studio space from the space map.\n\n"
                    "{{ space_code }} · {{ price_display }}\n\n"
                    'They wrote: "{{ requester_message }}"\n\n'
                    "Review the request: {{ review_url }}\n\n"
                    "Approving notifies the member. You still finalize the agreement in Airtable.\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} asked for a studio space from the space map.</p>"
                    '<p><strong><a href="{{ review_url }}">{{ space_code }}</a></strong> · {{ price_display }}</p>'
                    "<p>They wrote: &ldquo;{{ requester_message }}&rdquo;</p>"
                    '<p><a href="{{ review_url }}">Review the request</a></p>'
                    "<p>Approving notifies the member. You still finalize the agreement in Airtable.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # space.cubby_requested — same shape as a lease ask, now routed to the makerspace admins
    # (the request flow was lightened). The member-facing word "cubby" is retired in favour of
    # "shelf" here too, since this copy is rendered to whoever reads the notification.
    "space.cubby_requested": EventCopy(
        placeholders=("member_name", "space_code", "price_display", "requester_message", "review_url"),
        sample_context={
            "member_name": "Robin Vale",
            "space_code": "C12",
            "price_display": "$25.00/mo",
            "requester_message": "For glaze storage between firings.",
            "review_url": "https://pastlives.example/info/requests/review/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} wants shelf {{ space_code }}",
                body_text="{{ member_name }} asked for shelf {{ space_code }} ({{ price_display }}).",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} wants shelf {{ space_code }}",
                body_text=(
                    "{{ member_name }} asked for a shelf from the space map.\n\n"
                    "{{ space_code }} · {{ price_display }}\n\n"
                    'They wrote: "{{ requester_message }}"\n\n'
                    "Review the request: {{ review_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} asked for a shelf from the space map.</p>"
                    '<p><strong><a href="{{ review_url }}">{{ space_code }}</a></strong> · {{ price_display }}</p>'
                    "<p>They wrote: &ldquo;{{ requester_message }}&rdquo;</p>"
                    '<p><a href="{{ review_url }}">Review the request</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # space.request_approved — the member hears yes. Says plainly that a human finalizes the
    # paperwork, so nobody waits for an automatic lease that never arrives.
    "space.request_approved": EventCopy(
        placeholders=("space_code", "price_display", "audience_label", "space_url"),
        sample_context={
            "space_code": "A9",
            "price_display": "$420.00/mo",
            "audience_label": "the makerspace admins",
            "space_url": "https://pastlives.example/info/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your request for {{ space_code }} was approved",
                body_text="{{ space_code }} ({{ price_display }}) is yours to claim — {{ audience_label }} "
                "will be in touch to finalize it.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your request for {{ space_code }} was approved",
                body_text=(
                    "Good news — your request was approved.\n\n"
                    "{{ space_code }} · {{ price_display }}\n\n"
                    "We'll be in touch soon to finalize the paperwork.\n\n"
                    "See it on the map: {{ space_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Good news — your request was approved.</p>"
                    '<p><strong><a href="{{ space_url }}">{{ space_code }}</a></strong> · {{ price_display }}</p>'
                    "<p>We'll be in touch soon to finalize the paperwork.</p>"
                    '<p><a href="{{ space_url }}">See it on the map</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # space.request_declined — the member hears no, carrying the reviewer's own words and a
    # way straight back to the map to look at what else is open.
    "space.request_declined": EventCopy(
        placeholders=("space_code", "reviewer_notes", "space_url"),
        sample_context={
            "space_code": "A9",
            "reviewer_notes": "That one is spoken for, but B4 opens up next month.",
            "space_url": "https://pastlives.example/info/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Update on your {{ space_code }} request",
                body_text="{{ space_code }} isn't available for you right now: {{ reviewer_notes }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Update on your {{ space_code }} request",
                body_text=(
                    "Thanks for asking about {{ space_code }}. That space is not available at this "
                    "time:\n\n{{ reviewer_notes }}\n\n"
                    "Find a space: {{ space_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Thanks for asking about <strong>{{ space_code }}</strong>. That space is not "
                    "available at this time. Click below to find another space.</p>"
                    "<p>{{ reviewer_notes }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ space_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Find a Space</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # feedback.request_updated — the sender of a Feedback page request hears where it stands
    # (#693). note_line / note_block are the comment written in the same save, pre-built by
    # FeedbackRequest._notify_sender and empty when there is none: the guarded note without
    # an {% if %}. status_phrase reads after "is" ("being built", "fixed", "not planned").
    "feedback.request_updated": EventCopy(
        placeholders=("request_subject", "status_label", "status_phrase", "request_url", "note_line", "note_block"),
        sample_context={
            "request_subject": "Let me book the laser cutter from my phone",
            "status_label": "Planned",
            "status_phrase": "planned",
            "request_url": "https://pastlives.example/feedback/#request-12",
            "note_line": "A note from Past Lives:\nGood idea. It is next after the kiln work.\n\n",
            "note_block": mark_safe(  # trusted app-built markup, like the event.reminder sample
                "<p><strong>A note from Past Lives:</strong></p><p>Good idea. It is next after the kiln work.</p>"
            ),
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your request is {{ status_phrase }}",
                body_text="{{ request_subject }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your request: {{ request_subject }} is {{ status_phrase }}",
                body_text=(
                    'Thanks for telling us what you need. Your request "{{ request_subject }}" '
                    "is {{ status_phrase }}.\n\n"
                    "{{ note_line }}"
                    "See your request: {{ request_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Thanks for telling us what you need. Your request "
                    '<strong><a href="{{ request_url }}">{{ request_subject }}</a></strong> '
                    "is {{ status_phrase }}.</p>"
                    "{{ note_block }}"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ request_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See Your Request</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # feedback.request_live — the release that delivers a request shipped (#693 part 2).
    # status_phrase is "live" or "fixed"; changelog_url opens the release's entry in the
    # changelog; request_url is the request on the sender's Feedback page.
    "feedback.request_live": EventCopy(
        placeholders=("request_subject", "status_phrase", "release_title", "changelog_url", "request_url"),
        sample_context={
            "request_subject": "Let me book the laser cutter from my phone",
            "status_phrase": "live",
            "release_title": "Book equipment from your phone",
            "changelog_url": "https://pastlives.example/home/#changelog-701-phone-booking",
            "request_url": "https://pastlives.example/feedback/#request-12",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="You asked for this. It's {{ status_phrase }} now.",
                body_text="{{ request_subject }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You asked for {{ request_subject }}. It's {{ status_phrase }} now.",
                body_text=(
                    'You asked for "{{ request_subject }}". It\'s {{ status_phrase }} now, in this '
                    "update: {{ release_title }}.\n\n"
                    "See what's new: {{ changelog_url }}\n"
                    "Your request: {{ request_url }}\n\n"
                    "Thanks for telling us what you need.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    '<p>You asked for <strong><a href="{{ request_url }}">{{ request_subject }}</a></strong>. '
                    "It's {{ status_phrase }} now, in this update: "
                    '<a href="{{ changelog_url }}">{{ release_title }}</a>.</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ changelog_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See What's New</a></p>"
                    "<p>Thanks for telling us what you need.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # feedback.comment_added / feedback.member_replied — the comment thread on a Feedback page
    # request. The comment itself is the content, so the email shows it whole (escaped, line
    # breaks kept). request_url opens the request on the sender's Feedback page; inbox_url opens
    # it in the admin Feedback inbox.
    "feedback.comment_added": EventCopy(
        placeholders=("request_subject", "comment_body", "request_url"),
        sample_context={
            "request_subject": "Let me book the laser cutter from my phone",
            "comment_body": "Thanks for this! Which phone do you use? A screenshot of what you see would help.",
            "request_url": "https://pastlives.example/feedback/#request-12",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Past Lives wrote on your request",
                body_text="{{ comment_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Past Lives wrote on your request: {{ request_subject }}",
                body_text=(
                    'Past Lives wrote on your request "{{ request_subject }}":\n\n'
                    "{{ comment_body }}\n\n"
                    "Read it and reply: {{ request_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Past Lives wrote on your request "
                    '<strong><a href="{{ request_url }}">{{ request_subject }}</a></strong>:</p>'
                    '<p style="white-space:pre-line;">{{ comment_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ request_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "feedback.member_replied": EventCopy(
        placeholders=("sender_name", "request_subject", "comment_body", "inbox_url"),
        sample_context={
            "sender_name": "Maya Okafor",
            "request_subject": "Let me book the laser cutter from my phone",
            "comment_body": "It is a Pixel 8. I attached what the page looks like.",
            "inbox_url": "https://pastlives.example/manage/feedback/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ sender_name }} wrote back on a request",
                body_text="{{ comment_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ sender_name }} wrote back: {{ request_subject }}",
                body_text=(
                    '{{ sender_name }} wrote back on their request "{{ request_subject }}":\n\n'
                    "{{ comment_body }}\n\n"
                    "Read it and answer: {{ inbox_url }}\n\n"
                    "You get this as a Webmaster, or because it is assigned to you.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ sender_name }} wrote back on their request "
                    '<strong><a href="{{ inbox_url }}">{{ request_subject }}</a></strong>:</p>'
                    '<p style="white-space:pre-line;">{{ comment_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ inbox_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Answer</a></p>"
                    "<p>You get this as a Webmaster, or because it is assigned to you.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # feedback.request_assigned — an admin handed a request to one person (#1678). The email carries
    # the request whole (the message escaped, line breaks kept) and links its page, where the photos
    # are; photos_line is pre-built because the copy renderer has no conditionals.
    "feedback.request_assigned": EventCopy(
        placeholders=("sender_name", "request_subject", "request_message", "photos_line", "request_url"),
        sample_context={
            "sender_name": "Maya Okafor",
            "request_subject": "The wiki search finds nothing",
            "request_message": "I searched for laser and got no results, but there is a laser page.",
            "photos_line": "1 photo came with it. See it on the request page.",
            "request_url": "https://pastlives.example/manage/feedback/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A request was assigned to you",
                body_text="{{ request_subject }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Assigned to you: {{ request_subject }}",
                body_text=(
                    'A feedback request from {{ sender_name }} was assigned to you: "{{ request_subject }}".\n\n'
                    "{{ request_message }}\n\n"
                    "{{ photos_line }}\n\n"
                    "Open it and answer: {{ request_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>A feedback request from {{ sender_name }} was assigned to you: "
                    '<strong><a href="{{ request_url }}">{{ request_subject }}</a></strong></p>'
                    '<p style="white-space:pre-line;">{{ request_message }}</p>'
                    "<p>{{ photos_line }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ request_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Open And Answer</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # orientation.message_to_member / orientation.message_to_orientors — the message thread on an
    # orientation booking (the shared thread, core.threads). The message itself is the content,
    # so the email shows it whole (escaped, line breaks kept). booking_url opens the member's
    # booking page, or the request page's Messages card for the orientors.
    "orientation.message_to_member": EventCopy(
        placeholders=("author_name", "owner_name", "orientation_name", "message_body", "booking_url"),
        sample_context={
            "author_name": "Sam Rivera",
            "owner_name": "Ceramics Guild",
            "orientation_name": "Wheel Throwing",
            "message_body": "Bring closed toe shoes and clothes that can get muddy. See you Saturday!",
            "booking_url": "https://pastlives.example/orientation/bookings/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} wrote about your orientation",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A message about your {{ owner_name }} orientation",
                body_text=(
                    "{{ author_name }} wrote about your {{ orientation_name }} orientation "
                    "with {{ owner_name }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and reply: {{ booking_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} wrote about your "
                    '<strong><a href="{{ booking_url }}">{{ orientation_name }}</a></strong> orientation '
                    "with {{ owner_name }}:</p>"
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ booking_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "orientation.message_to_orientors": EventCopy(
        placeholders=("member_name", "owner_name", "orientation_name", "message_body", "booking_url"),
        sample_context={
            "member_name": "Maya Okafor",
            "owner_name": "Ceramics Guild",
            "orientation_name": "Wheel Throwing",
            "message_body": "Could we do an hour later? I get off work at 5.",
            "booking_url": "https://pastlives.example/orientation/bookings/12/respond/#messages",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} wrote about their orientation",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} wrote about their {{ owner_name }} orientation",
                body_text=(
                    "{{ member_name }} wrote about their {{ orientation_name }} orientation "
                    "with {{ owner_name }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and answer: {{ booking_url }}\n\n"
                    "You get this as an Orientor for {{ owner_name }}.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} wrote about their "
                    '<strong><a href="{{ booking_url }}">{{ orientation_name }}</a></strong> orientation '
                    "with {{ owner_name }}:</p>"
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ booking_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Answer</a></p>"
                    "<p>You get this as an Orientor for {{ owner_name }}.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # orientation.confirmed_to_lead — a guild orientation was confirmed (#1127); the lead and
    # every Co-Lead (#1134) hear who is orienting whom, for what, when. One send per person, so
    # greeting_name is the reader's own name. orientor_name is who runs it (oriented_by), else
    # who confirmed it, else "Someone". booking_url is the request page the reader can open.
    "orientation.confirmed_to_lead": EventCopy(
        placeholders=(
            "greeting_name",
            "orientor_name",
            "member_name",
            "orientation_name",
            "owner_name",
            "starts_at",
            "booking_url",
        ),
        sample_context={
            "greeting_name": "Jordan Reyes",
            "orientor_name": "Sam Turner",
            "member_name": "Maya Okafor",
            "orientation_name": "Wheel Throwing",
            "owner_name": "Ceramics Guild",
            "starts_at": "Thursday, November 12 at 6:00 PM",
            "booking_url": "https://pastlives.example/orientation/bookings/12/respond/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Orientation confirmed",
                body_text=(
                    "{{ orientor_name }} is orienting {{ member_name }} for {{ orientation_name }} on {{ starts_at }}."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ orientor_name }} is orienting {{ member_name }} for {{ orientation_name }} on {{ starts_at }}",
                body_text=(
                    "Hi {{ greeting_name }},\n\n"
                    "{{ orientor_name }} is orienting {{ member_name }} for {{ orientation_name }} "
                    "on {{ starts_at }}.\n\n"
                    "Orientor: {{ orientor_name }}\n"
                    "Member: {{ member_name }}\n"
                    "Orientation: {{ orientation_name }}, {{ owner_name }}\n"
                    "When: {{ starts_at }}\n\n"
                    "See the booking: {{ booking_url }}\n\n"
                    "You get this as the guild lead or a Co-Lead for {{ owner_name }}.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ greeting_name }},</p>"
                    "<p>{{ orientor_name }} is orienting {{ member_name }} for "
                    "<strong>{{ orientation_name }}</strong> on {{ starts_at }}.</p>"
                    "<p><strong>Orientor:</strong> {{ orientor_name }}<br>"
                    "<strong>Member:</strong> {{ member_name }}<br>"
                    "<strong>Orientation:</strong> {{ orientation_name }}, {{ owner_name }}<br>"
                    "<strong>When:</strong> {{ starts_at }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ booking_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See The Booking</a></p>"
                    "<p>You get this as the guild lead or a Co-Lead for {{ owner_name }}.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # class.message_to_instructors / class.message_to_reviewers — the message thread on a class
    # between its instructors and its reviewers (the shared thread, core.threads, #975). The
    # message itself is the content, so the email shows it whole (escaped, line breaks kept).
    # messages_url is the class's stable messages link, which lands each reader on their page.
    "class.message_to_instructors": EventCopy(
        placeholders=("author_name", "class_title", "message_body", "messages_url"),
        sample_context={
            "author_name": "Jay Holtman",
            "class_title": "Make Two Mugs",
            "message_body": "Could you add a photo of a finished mug? Everything else looks ready.",
            "messages_url": "https://pastlives.example/classes/teach/classes/12/messages/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} wrote about {{ class_title }}",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A message about your class {{ class_title }}",
                body_text=(
                    "{{ author_name }} wrote about your class {{ class_title }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and reply: {{ messages_url }}\n\n"
                    "You can reply any time. You do not need to resubmit the class.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} wrote about your class "
                    '<strong><a href="{{ messages_url }}">{{ class_title }}</a></strong>:</p>'
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ messages_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>You can reply any time. You do not need to resubmit the class.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # class.under_minimum — a day before registration closes, the class is still short of its
    # minimum signups (#1182). To every instructor; names the count, the minimum, how many more
    # it needs and when it will be cancelled. on_date / on_date_and_time say when the class first meets
    # and arrive PRE-BUILT with their leading " on ", empty for a class with no dates, so no space
    # goes before them (#1955).
    "class.under_minimum": EventCopy(
        placeholders=(
            "class_title",
            "on_date",
            "on_date_and_time",
            "confirmed_count",
            "minimum_signups",
            "needed_count",
            "cancel_at",
            "manage_url",
        ),
        sample_context={
            "class_title": "Make Two Mugs",
            "on_date": " on Sunday, November 22",
            "on_date_and_time": " on Sunday, November 22 at 6:00 PM",
            "confirmed_count": "2",
            "minimum_signups": "4",
            "needed_count": "2",
            "cancel_at": "Friday, November 20 at 6:00 PM",
            "manage_url": "https://pastlives.example/classes/teach/classes/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ class_title }}{{ on_date }} needs {{ needed_count }} more signups",
                body_text=(
                    "{{ confirmed_count }} of the {{ minimum_signups }} it needs to run. "
                    "It will be cancelled on {{ cancel_at }} if it is still short."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ class_title }}{{ on_date }} needs {{ needed_count }} more signups to run",
                body_text=(
                    "Your class {{ class_title }}{{ on_date_and_time }} has {{ confirmed_count }} "
                    "confirmed signups. "
                    "It needs {{ minimum_signups }} to run, so {{ needed_count }} more.\n\n"
                    "If it is still short when registration closes on {{ cancel_at }}, it will be "
                    "cancelled and everyone who signed up will be refunded.\n\n"
                    "To run it anyway, lower or clear the minimum before then: {{ manage_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Your class <strong>{{ class_title }}</strong>{{ on_date_and_time }} has "
                    "{{ confirmed_count }} confirmed signups. It needs {{ minimum_signups }} to run, "
                    "so {{ needed_count }} more.</p>"
                    "<p>If it is still short when registration closes on <strong>{{ cancel_at }}</strong>, "
                    "it will be cancelled and everyone who signed up will be refunded.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ manage_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Manage Your Class</a></p>"
                    "<p>To run it anyway, lower or clear the minimum before then.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "class.message_to_reviewers": EventCopy(
        placeholders=("author_name", "class_title", "message_body", "messages_url"),
        sample_context={
            "author_name": "Erin Horgan",
            "class_title": "Make Two Mugs",
            "message_body": "I added the mug photo. Is the materials list detailed enough now?",
            "messages_url": "https://pastlives.example/classes/teach/classes/12/messages/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} wrote about {{ class_title }}",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ author_name }} wrote about {{ class_title }}",
                body_text=(
                    "{{ author_name }} wrote about their class {{ class_title }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and answer: {{ messages_url }}\n\n"
                    "You get this as a reviewer of this class.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} wrote about their class "
                    '<strong><a href="{{ messages_url }}">{{ class_title }}</a></strong>:</p>'
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ messages_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Answer</a></p>"
                    "<p>You get this as a reviewer of this class.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # kiln.crew_replied / kiln.maker_replied — the reply thread on a kiln ticket (#691). The
    # message itself is the content, so the email shows it whole (escaped, line breaks kept).
    # ticket_label is "Ticket 412"; ticket_summary is "Glaze · 3 pieces"; ticket_url opens
    # the ticket's messages on the members site, where a class guest can reach it too.
    # photo_text / photo_block (crew only, #1026) say a photo is attached and link the ticket,
    # never the image; both are blank for a message without one.
    "kiln.crew_replied": EventCopy(
        placeholders=(
            "author_name",
            "ticket_label",
            "ticket_summary",
            "reply_body",
            "ticket_url",
            "photo_text",
            "photo_block",
        ),
        sample_context={
            "author_name": "Dana Reyes",
            "ticket_label": "Ticket 412",
            "ticket_summary": "Glaze · 3 pieces",
            "reply_body": "Hi Maya! Quick check before these go in: is the bottom of the bowl glazed? See the photo.",
            "ticket_url": "https://pastlives.example/kiln/412/#kiln-messages",
            "photo_text": (
                "A photo is attached. Open the ticket to see it: https://pastlives.example/kiln/412/#kiln-messages\n\n"
            ),
            "photo_block": mark_safe(  # trusted app-built markup, like kiln.services._photo_lines builds it
                '<p><a href="https://pastlives.example/kiln/412/#kiln-messages">'
                "A photo is attached. Open the ticket to see it</a>.</p>"
            ),
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="The kiln crew wrote on {{ ticket_label }}",
                body_text="{{ author_name }}: {{ reply_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="The kiln crew wrote on your {{ ticket_label }}",
                body_text=(
                    "{{ author_name }} from the Ceramics Guild kiln crew wrote on your "
                    "{{ ticket_label }} ({{ ticket_summary }}):\n\n"
                    "{{ reply_body }}\n\n"
                    "{{ photo_text }}"
                    "Read it and reply: {{ ticket_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} from the Ceramics Guild kiln crew wrote on your "
                    '<strong><a href="{{ ticket_url }}">{{ ticket_label }}</a></strong> ({{ ticket_summary }}):</p>'
                    '<p style="white-space:pre-line;">{{ reply_body }}</p>'
                    "{{ photo_block }}"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ ticket_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "kiln.maker_replied": EventCopy(
        placeholders=("author_name", "ticket_label", "ticket_summary", "reply_body", "ticket_url"),
        sample_context={
            "author_name": "Maya Okafor",
            "ticket_label": "Ticket 412",
            "ticket_summary": "Glaze · 3 pieces",
            "reply_body": "Yes, it is Cone 6. I bought it at Georgies last month. Thanks for checking!",
            "ticket_url": "https://pastlives.example/kiln/412/#kiln-messages",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} wrote on {{ ticket_label }}",
                body_text="{{ reply_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ author_name }} wrote on kiln {{ ticket_label }}",
                body_text=(
                    "{{ author_name }} wrote on kiln {{ ticket_label }} ({{ ticket_summary }}):\n\n"
                    "{{ reply_body }}\n\n"
                    "Read it and reply: {{ ticket_url }}\n\n"
                    "You get this as Ceramics Guild staff.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} wrote on kiln "
                    '<strong><a href="{{ ticket_url }}">{{ ticket_label }}</a></strong> ({{ ticket_summary }}):</p>'
                    '<p style="white-space:pre-line;">{{ reply_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ ticket_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>You get this as Ceramics Guild staff.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # kiln.ticket_deleted — the crew or a site admin deleted a maker's ticket with a note
    # (#1025), so the copy names the person and never calls an admin crew. The ticket is gone,
    # so nothing links to it: ticket_description is the piece in words ("Glaze · 3 pieces ·
    # Standard 266"), note is the reason given, and tickets_url opens My Tickets.
    "kiln.ticket_deleted": EventCopy(
        placeholders=("author_name", "ticket_label", "ticket_description", "note", "tickets_url"),
        sample_context={
            "author_name": "Dana Reyes",
            "ticket_label": "Ticket 412",
            "ticket_description": "Glaze · 3 pieces · Standard 266",
            "note": "One of the bowls cracked on the cart, so I took the ticket down. Sorry, Maya!",
            "tickets_url": "https://pastlives.example/kiln/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ ticket_label }} was deleted",
                body_text="{{ ticket_description }}. {{ author_name }}: {{ note }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your kiln {{ ticket_label }} was deleted",
                body_text=(
                    "{{ author_name }} deleted your kiln "
                    "{{ ticket_label }} ({{ ticket_description }}) and said why:\n\n"
                    "{{ note }}\n\n"
                    "The ticket, its photos and its messages are gone. If the piece still needs a firing, "
                    "start a new ticket from My Tickets: {{ tickets_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} deleted your kiln "
                    "<strong>{{ ticket_label }}</strong> ({{ ticket_description }}) and said why:</p>"
                    '<p style="white-space:pre-line;">{{ note }}</p>'
                    "<p>The ticket, its photos and its messages are gone. If the piece still needs a firing, "
                    "start a new ticket from My Tickets.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ tickets_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Open My Tickets</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # kiln.use_report_monthly — the kiln crew's Kiln Use Overview (#1228). The email ships as a
    # structural body (kiln/emails/kiln_use_report.*), so this copy is the catalogue's
    # documentation and the fallback for the bell row; summary is the bell's line.
    "kiln.use_report_monthly": EventCopy(
        placeholders=("month", "summary", "log_url"),
        sample_context={
            "month": "October 2026",
            "summary": "October 2026: 6 bisque runs, 4 glaze runs, 87 pieces fired.",
            "log_url": "https://pastlives.example/kiln/log/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(subject="Kiln Use Overview", body_text="{{ summary }}"),
            Channel.EMAIL: ChannelCopy(
                subject="Kiln Use Overview: {{ month }}",
                body_text="{{ summary }}\n\nKiln Log: {{ log_url }}\n\nPast Lives Makerspace",
                body_html='<p>{{ summary }}</p><p><a href="{{ log_url }}">Open the Kiln Log</a></p>',
            ),
        },
    ),
    # kiln.ready_for_pickup — one notice per maker per unloaded firing (#691 part 3). Built by
    # kiln.services.PickupNotice: headline says ready, back in the queue, or some of each;
    # summary is the bell's line; pieces_text / pieces_block list every piece with the crew's
    # note under one that did not come out right, and a link to the ticket when the note has a
    # photo (#1026) (pieces_block is escaped where it is built).
    "kiln.ready_for_pickup": EventCopy(
        placeholders=(
            "headline",
            "summary",
            "firing_name",
            "pieces_text",
            "pieces_block",
            "unloaded_line",
            "tickets_url",
        ),
        sample_context={
            "headline": "Some of your pieces are ready for pickup",
            "summary": (
                "Ticket 412 came out of Glaze firing 88. It is on the pickup shelf. Ticket 411 was not fired "
                "and was put back in the queue. The kiln crew left you a note."
            ),
            "firing_name": "Glaze firing 88",
            "pieces_text": (
                "Ticket 411 (Glaze · 1 piece): Back in the queue\n"
                "  Stuck to the shelf. Sam Whitlock: The shelf was full, so it goes in the next glaze firing.\n"
                "Ticket 412 (Glaze · 3 pieces): Ready for pickup"
            ),
            "pieces_block": mark_safe(  # trusted app-built markup, like kiln.services.PickupNotice builds it
                '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
                'style="margin:0 0 22px;border:1px solid #e3e7ec;border-radius:10px;">'
                '<tr><td style="padding:12px;border-top:1px solid #e3e7ec;">'
                '<a href="https://pastlives.example/kiln/411/" style="color:#092E4C;font-weight:700;">Ticket 411</a> '
                '<span style="font-size:14px;color:#5B6B77;">Glaze · 1 piece · Back in the queue</span><br>'
                '<span style="white-space:pre-line;">Stuck to the shelf. Sam Whitlock: The shelf was full, '
                "so it goes in the next glaze firing.</span></td></tr>"
                '<tr><td style="padding:12px;border-top:1px solid #e3e7ec;">'
                '<a href="https://pastlives.example/kiln/412/" style="color:#092E4C;font-weight:700;">Ticket 412</a> '
                '<span style="font-size:14px;color:#5B6B77;">Glaze · 3 pieces · Ready for pickup</span></td></tr>'
                "</table>"
            ),
            "unloaded_line": "Unloaded Tue, Oct 7 by Sam Whitlock.",
            "tickets_url": "https://pastlives.example/kiln/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(subject="{{ headline }}", body_text="{{ summary }}"),
            Channel.EMAIL: ChannelCopy(
                subject="{{ headline }}",
                body_text=(
                    "{{ summary }}\n\n"
                    "{{ pieces_text }}\n\n"
                    "{{ unloaded_line }} Something not right with a piece? Reply on its ticket and the "
                    "kiln crew will see it.\n\n"
                    "See your kiln tickets: {{ tickets_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    '<p style="margin:0 0 6px;font-size:13px;color:#5B6B77;text-transform:uppercase;'
                    'letter-spacing:0.06em;">Ceramics Guild · Kiln tickets</p>'
                    '<h1 style="margin:0 0 14px;font-size:24px;line-height:1.25;color:#092E4C;">{{ headline }}</h1>'
                    "<p>{{ summary }}</p>"
                    "{{ pieces_block }}"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ tickets_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See Your Kiln Tickets</a></p>"
                    '<p style="font-size:14px;color:#5B6B77;">{{ unloaded_line }} Something not right with a '
                    "piece? Reply on its ticket and the kiln crew will see it.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_confirmed — the member's booking receipt (forced email with the
    # calendar invite attached by the emit call). One primary CTA to the equipment page.
    "equipment.reservation_confirmed": EventCopy(
        # cancellation_policy is the late fee sentence while the equipment charges one and ""
        # otherwise (#456). Copy lives in a DB row on production: the deploy's
        # seed_notification_templates refreshes a row nobody has edited, so this default lands
        # there on its own; a row an admin edited (is_overridden) keeps its text, and the admin
        # adds the merge field from the editor. approval_line (#748) is "{manager} approved your
        # reservation. " when a manager approved a request and "" for an instant booking, so an
        # instant booking's email is unchanged.
        placeholders=(
            "member_name",
            "equipment_name",
            "reservation_when",
            "equipment_url",
            "cancellation_policy",
            "approval_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Saturday, September 12, 2:00 PM to 4:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "cancellation_policy": "Cancel at least 24 hours ahead. Cancelling later costs a $15.00 late fee.",
            "approval_line": "Sami Lee approved your reservation. ",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reservation confirmed",
                body_text="{{ equipment_name }}: {{ reservation_when }}. See you there.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Reserved: {{ equipment_name }}, {{ reservation_when }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ approval_line }}Your reservation is set.\n\n"
                    "{{ equipment_name }}\n{{ reservation_when }}\n\n"
                    "A calendar invite is attached. If your plans change, you can cancel "
                    "from the equipment page and the time opens up for someone else. "
                    "{{ cancellation_policy }}\n\n"
                    "See your reservation: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>{{ approval_line }}Your reservation is set.</p>"
                    '<p><strong><a href="{{ equipment_url }}">{{ equipment_name }}</a></strong><br>'
                    "{{ reservation_when }}</p>"
                    "<p>A calendar invite is attached. If your plans change, you can cancel from the "
                    "equipment page and the time opens up for someone else. {{ cancellation_policy }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See Your Reservation</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_requested — the member's receipt for a request on equipment that needs
    # approval (#748). One primary CTA to the equipment page, where the waiting row shows.
    "equipment.reservation_requested": EventCopy(
        placeholders=("member_name", "equipment_name", "reservation_when", "equipment_url"),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Tuesday, October 20, 10:00 AM to 12:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reservation requested",
                body_text="{{ equipment_name }}: {{ reservation_when }}. A manager will approve or decline it.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Requested: {{ equipment_name }}, {{ reservation_when }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your request is in. A manager approves each reservation on the {{ equipment_name }}.\n\n"
                    "{{ equipment_name }}\n{{ reservation_when }}\n\n"
                    "We hold the time for you and email you when they decide. "
                    "You can cancel any time from the equipment page.\n\n"
                    "See your reservation: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your request is in. A manager approves each reservation on the {{ equipment_name }}.</p>"
                    '<p><strong><a href="{{ equipment_url }}">{{ equipment_name }}</a></strong><br>'
                    "{{ reservation_when }}</p>"
                    "<p>We hold the time for you and email you when they decide. "
                    "You can cancel any time from the equipment page.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See Your Reservation</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_needs_approval — the managers' ask (#748). member_name is the
    # REQUESTER, not the recipient, so no channel greets with it. purpose_line is
    # "Purpose: Sign blanks. " when the member gave one and "" otherwise. The one CTA opens
    # Manage > Reservations, where Approve and Decline are.
    "equipment.reservation_needs_approval": EventCopy(
        placeholders=(
            "member_name",
            "equipment_name",
            "reservation_when",
            "equipment_url",
            "purpose_line",
            "manage_url",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Tuesday, October 20, 10:00 AM to 12:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "purpose_line": "Purpose: Sign blanks. ",
            "manage_url": "https://pastlives.example/reservations/cnc-router/manage/?tab=reservations",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Needs approval: {{ equipment_name }}",
                body_text=(
                    "{{ member_name }} asked for {{ equipment_name }}, {{ reservation_when }}. "
                    "The time is held until a manager decides."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Needs approval: {{ equipment_name }}, {{ reservation_when }} ({{ member_name }})",
                body_text=(
                    "{{ member_name }} asked to reserve {{ equipment_name }} for {{ reservation_when }}.\n\n"
                    "{{ purpose_line }}The time is held until a manager decides.\n\n"
                    "Approve or decline: {{ manage_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    '<p>{{ member_name }} asked to reserve <strong><a href="{{ equipment_url }}">{{ equipment_name }}'
                    "</a></strong> for {{ reservation_when }}.</p>"
                    "<p>{{ purpose_line }}The time is held until a manager decides.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ manage_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Approve or Decline</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_message_to_member / equipment.reservation_message_to_managers — the
    # message thread on an equipment reservation (the shared thread, core.threads). The message
    # itself is the content, so the email shows it whole (escaped, line breaks kept).
    # reservation_url opens the member's Reservations page Bookings tab, or the equipment's
    # Manage > Reservations tab for the managers, with the thread open.
    "equipment.reservation_message_to_member": EventCopy(
        placeholders=("author_name", "equipment_name", "reservation_when", "message_body", "reservation_url"),
        sample_context={
            "author_name": "Sami Lee",
            "equipment_name": "CNC Router",
            "reservation_when": "Tuesday, October 20, 10:00 AM to 12:00 PM",
            "message_body": "Which bit are you using? The 1/4 inch downcut is out for sharpening.",
            "reservation_url": "https://pastlives.example/reservations/?view=bookings&messages=res-12",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ author_name }} wrote about your {{ equipment_name }} reservation",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A message about your {{ equipment_name }} reservation",
                body_text=(
                    "{{ author_name }} wrote about your {{ equipment_name }} reservation, "
                    "{{ reservation_when }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and reply: {{ reservation_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ author_name }} wrote about your "
                    '<strong><a href="{{ reservation_url }}">{{ equipment_name }}</a></strong> reservation, '
                    "{{ reservation_when }}:</p>"
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ reservation_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Reply</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    "equipment.reservation_message_to_managers": EventCopy(
        placeholders=("member_name", "equipment_name", "reservation_when", "message_body", "reservation_url"),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Tuesday, October 20, 10:00 AM to 12:00 PM",
            "message_body": "I'm cutting 3/4 inch plywood sign blanks. Is the downcut bit OK for that?",
            "reservation_url": "https://pastlives.example/reservations/cnc-router/manage/?tab=reservations&messages=res-12",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} wrote about their {{ equipment_name }} reservation",
                body_text="{{ message_body }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} wrote about their {{ equipment_name }} reservation",
                body_text=(
                    "{{ member_name }} wrote about their {{ equipment_name }} reservation, "
                    "{{ reservation_when }}:\n\n"
                    "{{ message_body }}\n\n"
                    "Read it and answer: {{ reservation_url }}\n\n"
                    "You get this as a manager of the {{ equipment_name }}.\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} wrote about their "
                    '<strong><a href="{{ reservation_url }}">{{ equipment_name }}</a></strong> reservation, '
                    "{{ reservation_when }}:</p>"
                    '<p style="white-space:pre-line;">{{ message_body }}</p>'
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ reservation_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Read And Answer</a></p>"
                    "<p>You get this as a manager of the {{ equipment_name }}.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_declined — a manager declined the member's request (#748), with the
    # required reason; the one CTA sends them back to pick another time. refund_line (#749) is the
    # refund sentence, ending in a space, when the request was paid; "" otherwise.
    "equipment.reservation_declined": EventCopy(
        placeholders=(
            "member_name",
            "equipment_name",
            "reservation_when",
            "equipment_url",
            "manager_name",
            "decline_reason",
            "refund_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Tuesday, October 20, 10:00 AM to 12:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "manager_name": "Sami Lee",
            "decline_reason": "The spindle is out for repair that week.",
            "refund_line": "Your $50.00 has been refunded to your card. It can take 5 to 10 days to show. ",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your {{ equipment_name }} reservation was declined",
                body_text="{{ manager_name }} declined your {{ reservation_when }} request: {{ decline_reason }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your {{ equipment_name }} reservation was declined",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ manager_name }} declined your request for {{ equipment_name }}, {{ reservation_when }}. "
                    "{{ refund_line }}\n\n"
                    "Their reason: {{ decline_reason }}\n\n"
                    "Pick another time: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    '<p>{{ manager_name }} declined your request for <strong><a href="{{ equipment_url }}">'
                    "{{ equipment_name }}</a></strong>, {{ reservation_when }}. {{ refund_line }}</p>"
                    "<p>Their reason: {{ decline_reason }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Pick Another Time</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.credit_granted — a manager gave the member hourly credit on one item (#787).
    # The equipment name links to its page; one primary CTA to Book a Time there; the manager's
    # note rides note_line, "" when they wrote none.
    "equipment.credit_granted": EventCopy(
        placeholders=("member_name", "manager_name", "credit_hours", "equipment_name", "equipment_url", "note_line"),
        sample_context={
            "member_name": "Robin Vale",
            "manager_name": "Sami Lee",
            "credit_hours": "2 hours",
            "equipment_name": "CNC Router",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "note_line": "Their note: For the shop storage cabinet.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ credit_hours }} of credit on the {{ equipment_name }}",
                body_text="{{ manager_name }} credited you {{ credit_hours }}. It applies the next time you book there.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You have {{ credit_hours }} of credit on the {{ equipment_name }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ manager_name }} credited you {{ credit_hours }} on the {{ equipment_name }}. "
                    "It applies the next time you book there.\n\n"
                    "{{ note_line }}\n\n"
                    "Book a time: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    '<p>{{ manager_name }} credited you {{ credit_hours }} on the <strong><a href="{{ equipment_url }}">'
                    "{{ equipment_name }}</a></strong>. It applies the next time you book there.</p>"
                    "<p>{{ note_line }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Book a Time</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_cancelled_by_manager — carries the manager's required reason and
    # sends the member straight back to pick a new time.
    "equipment.reservation_cancelled_by_manager": EventCopy(
        # refund_line (#749) is the refund sentence, ending in a space, when the row was paid; "" otherwise.
        placeholders=(
            "member_name",
            "equipment_name",
            "reservation_when",
            "cancel_reason",
            "equipment_url",
            "refund_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Saturday, September 12, 2:00 PM to 4:00 PM",
            "cancel_reason": "The router is down for repair. Back Tuesday.",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "refund_line": "Your $50.00 has been refunded to your card. It can take 5 to 10 days to show. ",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your {{ equipment_name }} reservation was cancelled",
                body_text="A manager cancelled your {{ reservation_when }} reservation: {{ cancel_reason }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your {{ equipment_name }} reservation was cancelled",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "A manager cancelled your {{ equipment_name }} reservation for "
                    "{{ reservation_when }}. {{ refund_line }}\n\n"
                    "Their note: {{ cancel_reason }}\n\n"
                    "Pick a new time: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    '<p>A manager cancelled your <strong><a href="{{ equipment_url }}">{{ equipment_name }}'
                    "</a></strong> reservation for {{ reservation_when }}. {{ refund_line }}</p>"
                    "<p>Their note: {{ cancel_reason }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Pick a New Time</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # equipment.reservation_made — the managers' awareness ping. member_name here is the
    # RESERVER, not the recipient, so no channel greets with it (a "Hi {{ member_name }}"
    # would greet the wrong person).
    "equipment.reservation_made": EventCopy(
        placeholders=("member_name", "equipment_name", "reservation_when", "equipment_url"),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Saturday, September 12, 2:00 PM to 4:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="New reservation on {{ equipment_name }}",
                body_text="{{ member_name }} reserved {{ equipment_name }} for {{ reservation_when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="New reservation on {{ equipment_name }}",
                body_text=(
                    "{{ member_name }} reserved {{ equipment_name }} for {{ reservation_when }}.\n\n"
                    "See the schedule: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    '<p>{{ member_name }} reserved <strong><a href="{{ equipment_url }}">{{ equipment_name }}'
                    "</a></strong> for {{ reservation_when }}.</p>"
                    '<p><a href="{{ equipment_url }}">See the schedule</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
            # The #reservations channel broadcast — greeting-free (a channel has no
            # recipient); member_name is the RESERVER from the emit context, which is
            # legitimate shared information (locked privacy decision #5).
            Channel.DISCORD: ChannelCopy(
                subject="New reservation",
                body_text="{{ member_name }} reserved {{ equipment_name }}: {{ reservation_when }}.\n\n{{ equipment_url }}",
            ),
        },
    ),
    # equipment.reservation_cancelled — the member's own cancel confirmation (#456). late_fee_line
    # is the whole fee sentence with the Pay link when the cancel was late (the text body and the
    # bell row) and late_fee_html the same sentence with a real link (the HTML body); both are ""
    # otherwise, so the copy needs no conditional and a free cancel says nothing about fees.
    # refund_line (#749) is the refund sentence, ending in a space, when the row was paid; "" otherwise.
    "equipment.reservation_cancelled": EventCopy(
        placeholders=(
            "member_name",
            "equipment_name",
            "reservation_when",
            "equipment_url",
            "late_fee_line",
            "late_fee_html",
            "refund_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "equipment_name": "CNC Router",
            "reservation_when": "Saturday, September 12, 2:00 PM to 4:00 PM",
            "equipment_url": "https://pastlives.example/reservations/cnc-router/",
            "late_fee_line": (
                "A $15.00 late cancellation fee applies to this cancellation. "
                "Pay it at https://pastlives.example/late-fees/12/ and you'll get a receipt once it's paid."
            ),
            # App-built markup, marked safe the way the emit's value is, so the preview shows a link.
            "late_fee_html": mark_safe(
                "A $15.00 late cancellation fee applies to this cancellation. "
                '<a href="https://pastlives.example/late-fees/12/">Pay the late fee</a> '
                "and you'll get a receipt once it's paid."
            ),
            "refund_line": "Your $50.00 has been refunded to your card. It can take 5 to 10 days to show. ",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reservation cancelled",
                body_text="You cancelled your {{ equipment_name }} reservation for {{ reservation_when }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You cancelled your {{ equipment_name }} reservation",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You cancelled your {{ equipment_name }} reservation for {{ reservation_when }}. "
                    "The time is open for someone else. {{ refund_line }}{{ late_fee_line }}\n\n"
                    "Book again any time: {{ equipment_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    '<p>You cancelled your <strong><a href="{{ equipment_url }}">{{ equipment_name }}</a></strong> '
                    "reservation for {{ reservation_when }}. The time is open for someone else. "
                    "{{ refund_line }}{{ late_fee_html }}</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ equipment_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Book Again</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.late_fee_paid — the receipt for a late cancellation fee paid through Checkout (#456).
    "billing.late_fee_paid": EventCopy(
        placeholders=("member_name", "fee_amount", "fee_item", "paid_on", "fee_url"),
        sample_context={
            "member_name": "Robin Vale",
            "fee_amount": "$15.00",
            "fee_item": "CNC Router reservation, Sat Sep 12",
            "paid_on": "Saturday, September 12",
            "fee_url": "https://pastlives.example/late-fees/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Late cancellation fee paid",
                body_text="Your {{ fee_amount }} late cancellation fee for the {{ fee_item }} is paid. Thank you.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your late cancellation fee is paid",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your {{ fee_amount }} late cancellation fee is paid. Thank you.\n\n"
                    "For: {{ fee_item }}\nPaid on: {{ paid_on }}\n\n"
                    "You can book orientations and equipment again. "
                    "See the fee: {{ fee_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your <strong>{{ fee_amount }}</strong> late cancellation fee is paid. Thank you.</p>"
                    '<p>For: <a href="{{ fee_url }}">{{ fee_item }}</a><br>Paid on: {{ paid_on }}</p>'
                    "<p>You can book orientations and equipment again.</p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.fine_notice: the notice of a fine (#1676). What ships is membership/emails/fine_notice.{html,txt};
    # this is the plain copy behind it.
    "billing.fine_notice": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "deadline",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "deadline": "Wednesday, December 30 at 3:15 PM",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="You've been fined {{ fine_amount }}",
                body_text="You've been fined {{ fine_amount }}. You can contest it until {{ deadline }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You've been fined {{ fine_amount }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You've been fined {{ fine_amount }} ({{ fine_tier }}, {{ guild_name }}). "
                    "You can contest it until {{ deadline }}: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>You've been fined <strong>{{ fine_amount }}</strong> ({{ fine_tier }}, {{ guild_name }}).</p>"
                    '<p><a href="{{ fine_url }}">Contest this fine</a> by {{ deadline }}.</p>'
                ),
            ),
        },
    ),
    # billing.fine_decided: a contested fine was upheld, reduced or voided (#1676). The outcome arrives as one built
    # sentence, since the renderer has no conditionals.
    "billing.fine_decided": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "outcome_line",
            "decision_note",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "outcome_line": "Your fine was reduced from $100.00 to $50.00.",
            "decision_note": "The repair took less time than first thought.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your contested fine was decided",
                body_text="{{ outcome_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your contested fine was decided",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ outcome_line }}\n\n"
                    "Why: {{ decision_note }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p><strong>{{ outcome_line }}</strong></p>"
                    "<p>Why: {{ decision_note }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_cancelled: whoever sent a fine took it back within its 48 hours (#1676). Who is not named.
    "billing.fine_cancelled": EventCopy(
        placeholders=("member_name", "guild_name", "fine_tier", "fine_amount", "fine_url"),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your fine was cancelled",
                body_text="Your {{ fine_amount }} fine was cancelled. You owe nothing.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your fine was cancelled",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your {{ fine_amount }} fine was cancelled. You owe nothing.\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your <strong>{{ fine_amount }}</strong> fine was cancelled. You owe nothing.</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_invoice: the invoice for a fine that stands (#1676). What ships is
    # membership/emails/fine_invoice.{html,txt}; this is the plain copy behind it.
    "billing.fine_invoice": EventCopy(
        placeholders=("member_name", "guild_name", "fine_tier", "fine_amount", "fine_url"),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$50.00",
            "fine_url": "https://pastlives.example/fines/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Invoice for your {{ fine_amount }} fine",
                body_text="You owe {{ fine_amount }}. Pay it on the fine's page.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Invoice for your {{ fine_amount }} fine",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You owe {{ fine_amount }} for your fine ({{ fine_tier }}, {{ guild_name }}).\n\n"
                    "Pay it: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>You owe <strong>{{ fine_amount }}</strong> for your fine ({{ fine_tier }}, {{ guild_name }}).</p>"
                    '<p><a href="{{ fine_url }}">Pay it</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_paid: the receipt for a fine paid through Stripe Checkout (#1676).
    "billing.fine_paid": EventCopy(
        placeholders=("member_name", "guild_name", "fine_tier", "fine_amount", "fine_url", "paid_amount", "paid_line"),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$50.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "paid_amount": "$50.00",
            "paid_line": "You paid $50.00 for your fine on Wednesday, December 30 at 3:15 PM. Thank you.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="We got your {{ paid_amount }} payment",
                body_text="{{ paid_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Receipt for your fine",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ paid_line }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>{{ paid_line }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_refunded: money for a fine went back to the card (#1676). refund_issued says "View your booking".
    "billing.fine_refunded": EventCopy(
        placeholders=("member_name", "guild_name", "fine_tier", "fine_amount", "fine_url", "refund_amount"),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$50.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "refund_amount": "$50.00",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="We refunded {{ refund_amount }}",
                body_text="We refunded {{ refund_amount }} of what you paid for your fine.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Refund for your fine",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "We refunded {{ refund_amount }} of what you paid for your fine. It usually reaches your card in "
                    "5 to 10 business days.\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>We refunded <strong>{{ refund_amount }}</strong> of what you paid for your fine. It usually "
                    "reaches your card in 5 to 10 business days.</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_changed: a fine was reduced or voided after its invoice (#1676). What it means for the member's
    # money arrives as one built sentence, since the renderer has no conditionals.
    "billing.fine_changed": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "outcome_line",
            "money_line",
            "decision_note",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$50.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "outcome_line": "Your fine was reduced from $100.00 to $50.00.",
            "money_line": "You already paid it, so $50.00 goes back to your card.",
            "decision_note": "The repair took less time than first thought.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your fine was changed",
                body_text="{{ outcome_line }} {{ money_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your fine was changed",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "{{ outcome_line }} {{ money_line }}\n\n"
                    "Why: {{ decision_note }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p><strong>{{ outcome_line }}</strong> {{ money_line }}</p>"
                    "<p>Why: {{ decision_note }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_work_approved: the source of authority let the member work their fine off (#1676). What it takes off arrives
    # as one built sentence.
    "billing.fine_work_approved": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "work_note",
            "due_day",
            "work_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "work_note": "Resurface the bench top.",
            "due_day": "Friday, January 15",
            "work_line": "When it's done, you owe nothing.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Your fine is on hold",
                body_text="Your {{ fine_amount }} fine is on hold while you do the work agreed on, by {{ due_day }}. {{ work_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your fine is on hold",
                body_text=(
                    "Your {{ fine_amount }} fine is on hold, so you don't have to pay it now.\n\n"
                    "What you agreed to do, by {{ due_day }}: {{ work_note }}\n\n"
                    "{{ work_line }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Your <strong>{{ fine_amount }}</strong> fine is on hold, so you don't have to pay it now.</p>"
                    "<p>What you agreed to do, by <strong>{{ due_day }}</strong>: {{ work_note }}</p>"
                    "<p>{{ work_line }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_work_marked: the work was marked done or not good enough (#1676). The outcome arrives as one built sentence.
    "billing.fine_work_marked": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "work_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "work_line": "The work you agreed on is done. You owe nothing.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="The work on your fine was marked",
                body_text="{{ work_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="The work on your fine was marked",
                body_text=(
                    "{{ work_line }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ work_line }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_work_overdue: agreed work is past its due date and nobody has marked it (#1676).
    "billing.fine_work_overdue": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "work_note",
            "due_day",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "work_note": "Resurface the bench top.",
            "due_day": "Friday, January 15",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Is the work on {{ member_name }}'s fine done?",
                body_text="{{ member_name }} had until {{ due_day }} to work off a fine. It stays on hold until you mark it.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Is the work on {{ member_name }}'s fine done?",
                body_text=(
                    "{{ member_name }} had until {{ due_day }} to do this instead of paying a {{ fine_amount }} fine: {{ work_note }}\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "The fine stays on hold until you mark the work done or not good enough.\n\n"
                    "Mark it: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} had until <strong>{{ due_day }}</strong> to do this instead of paying a {{ fine_amount }} fine: {{ work_note }}</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    "<p>The fine stays on hold until you mark the work done or not good enough.</p>"
                    '<p><a href="{{ fine_url }}">Mark it</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_unpaid: a fine is still unpaid 30 days after its invoice (#1676). It flags it; nobody is suspended.
    "billing.fine_unpaid": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "invoiced_day",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "invoiced_day": "Friday, January 15",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }}'s fine is unpaid after 30 days",
                body_text="{{ member_name }} has not paid the {{ fine_amount }} fine invoiced on {{ invoiced_day }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }}'s fine is unpaid after 30 days",
                body_text=(
                    "{{ member_name }} has not paid the {{ fine_amount }} fine we invoiced on {{ invoiced_day }}.\n\n"
                    "For: {{ fine_tier }}, {{ guild_name }}\n\n"
                    "Nothing happens on its own. What to do next is up to you.\n\n"
                    "See the fine: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} has not paid the <strong>{{ fine_amount }}</strong> fine we invoiced on {{ invoiced_day }}.</p>"
                    "<p>For: {{ fine_tier }}, {{ guild_name }}</p>"
                    "<p>Nothing happens on its own. What to do next is up to you.</p>"
                    '<p><a href="{{ fine_url }}">See the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_needs_approval: a fine over $200, or paying its own writer for labor, waits for an admin (#1676).
    "billing.fine_needs_approval": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "issuer_name",
            "reason_line",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "issuer_name": "Sam Turner",
            "reason_line": "It is over $200.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A fine needs your approval",
                body_text="{{ issuer_name }} wants to fine {{ member_name }} {{ fine_amount }}. {{ reason_line }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A fine needs your approval",
                body_text=(
                    "{{ issuer_name }} wants to fine {{ member_name }} {{ fine_amount }} ({{ fine_tier }}, {{ guild_name }}).\n\n"
                    "Why it needs an admin: {{ reason_line }}\n\n"
                    "The notice goes out when one of you approves it: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ issuer_name }} wants to fine {{ member_name }} <strong>{{ fine_amount }}</strong> ({{ fine_tier }}, {{ guild_name }}).</p>"
                    "<p>Why it needs an admin: {{ reason_line }}</p>"
                    "<p>The notice goes out when one of you approves it.</p>"
                    '<p><a href="{{ fine_url }}">Review the fine</a></p>'
                ),
            ),
        },
    ),
    # billing.fine_contested: a member contested a fine; it is held until this reader decides it (#1676).
    "billing.fine_contested": EventCopy(
        placeholders=(
            "member_name",
            "guild_name",
            "fine_tier",
            "fine_amount",
            "fine_url",
            "contest_text",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "guild_name": "Wood Shop",
            "fine_tier": "Tier 2: Labor",
            "fine_amount": "$100.00",
            "fine_url": "https://pastlives.example/fines/12/",
            "contest_text": "I was not in the shop that day.",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} contested a fine",
                body_text="{{ member_name }} contested their {{ fine_amount }} fine. It is on hold until you decide it.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} contested a fine",
                body_text=(
                    "{{ member_name }} contested their {{ fine_amount }} fine ({{ fine_tier }}, {{ guild_name }}). It is on hold until you decide it.\n\n"
                    "What they said: {{ contest_text }}\n\n"
                    "Uphold, reduce or void it: {{ fine_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>{{ member_name }} contested their <strong>{{ fine_amount }}</strong> fine ({{ fine_tier }}, {{ guild_name }}). It is on hold until you decide it.</p>"
                    "<p>What they said: {{ contest_text }}</p>"
                    '<p><a href="{{ fine_url }}">Uphold, reduce or void it</a></p>'
                ),
            ),
        },
    ),
    # billing.orientation_bill — the one email a billed orientation sends (#1111): what it was,
    # the day, who ran it, the amount and a Pay link to the bill's own page (a GET there never
    # charges; only its Pay button opens Checkout).
    "billing.orientation_bill": EventCopy(
        placeholders=(
            "member_name",
            "orientation_name",
            "owner_name",
            "oriented_on",
            "oriented_by_name",
            "bill_amount",
            "bill_url",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "orientation_name": "Lathe Basics",
            "owner_name": "Wood Shop",
            "oriented_on": "Tuesday, November 3",
            "oriented_by_name": "Sam Turner",
            "bill_amount": "$40",
            "bill_url": "https://pastlives.example/orientation/bills/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Bill for your {{ orientation_name }} orientation",
                body_text="{{ bill_amount }} for the {{ orientation_name }} orientation on {{ oriented_on }}. Pay it online.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your bill for the {{ orientation_name }} orientation",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Thanks for taking the {{ orientation_name }} orientation with {{ owner_name }}. "
                    "You're marked as oriented. Here is the bill for it.\n\n"
                    "Orientation: {{ orientation_name }}, {{ owner_name }}\n"
                    "Day: {{ oriented_on }}\n"
                    "Run by: {{ oriented_by_name }}\n"
                    "Amount: {{ bill_amount }}\n\n"
                    "Pay it online: {{ bill_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Thanks for taking the <strong>{{ orientation_name }}</strong> orientation with "
                    "{{ owner_name }}. You're marked as oriented. Here is the bill for it.</p>"
                    "<p>Orientation: {{ orientation_name }}, {{ owner_name }}<br>"
                    "Day: {{ oriented_on }}<br>"
                    "Run by: {{ oriented_by_name }}<br>"
                    "Amount: <strong>{{ bill_amount }}</strong></p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ bill_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Pay {{ bill_amount }}</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.orientation_bill_reminder — the bill email again with reminder wording (#1120): the
    # same details and Pay link, plus the day it was sent. The daily job sends it at 7, 14 and
    # 30 days while the bill is unpaid.
    "billing.orientation_bill_reminder": EventCopy(
        placeholders=(
            "member_name",
            "orientation_name",
            "owner_name",
            "oriented_on",
            "oriented_by_name",
            "bill_amount",
            "billed_on",
            "bill_url",
        ),
        sample_context={
            "member_name": "Robin Vale",
            "orientation_name": "Lathe Basics",
            "owner_name": "Wood Shop",
            "oriented_on": "Tuesday, November 3",
            "oriented_by_name": "Sam Turner",
            "bill_amount": "$40",
            "billed_on": "Wednesday, November 4",
            "bill_url": "https://pastlives.example/orientation/bills/12/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Reminder: your {{ orientation_name }} orientation bill",
                body_text="{{ bill_amount }} for the {{ orientation_name }} orientation is still unpaid. Pay it online.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Reminder: your {{ orientation_name }} orientation bill",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "This is a reminder that your bill for the {{ orientation_name }} orientation with "
                    "{{ owner_name }} is still unpaid. We sent it on {{ billed_on }}.\n\n"
                    "Orientation: {{ orientation_name }}, {{ owner_name }}\n"
                    "Day: {{ oriented_on }}\n"
                    "Run by: {{ oriented_by_name }}\n"
                    "Amount: {{ bill_amount }}\n\n"
                    "Pay it online: {{ bill_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>This is a reminder that your bill for the <strong>{{ orientation_name }}</strong> "
                    "orientation with {{ owner_name }} is still unpaid. We sent it on {{ billed_on }}.</p>"
                    "<p>Orientation: {{ orientation_name }}, {{ owner_name }}<br>"
                    "Day: {{ oriented_on }}<br>"
                    "Run by: {{ oriented_by_name }}<br>"
                    "Amount: <strong>{{ bill_amount }}</strong></p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ bill_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Pay {{ bill_amount }}</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.orientation_bill_unpaid — the orientor who ran it hears that a bill they sent is
    # still unpaid at the last reminder (#1120), after ``unpaid_days`` (the last of BILL_REMINDER_DAYS): the member, the orientation, the amount and
    # the Bookings tab's Past list, where the bill's row offers Resend Bill and Cancel Bill.
    "billing.orientation_bill_unpaid": EventCopy(
        placeholders=(
            "orientor_name",
            "member_name",
            "orientation_name",
            "owner_name",
            "bill_amount",
            "billed_on",
            "unpaid_days",
            "reached_line",
            "bookings_url",
        ),
        sample_context={
            "orientor_name": "Sam Turner",
            "member_name": "Robin Vale",
            "orientation_name": "Lathe Basics",
            "owner_name": "Wood Shop",
            "bill_amount": "$40",
            "billed_on": "Wednesday, November 4",
            "unpaid_days": "30",
            "reached_line": "We've reminded them by email.",
            "bookings_url": "https://pastlives.example/orientations/?view=bookings&show=past",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="{{ member_name }} has not paid their orientation bill",
                body_text=(
                    "{{ bill_amount }} for the {{ orientation_name }} orientation, sent {{ billed_on }}, "
                    "is still unpaid. Resend or cancel it from the Bookings tab."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="{{ member_name }} has not paid their {{ orientation_name }} orientation bill",
                body_text=(
                    "Hi {{ orientor_name }},\n\n"
                    "The bill you sent {{ member_name }} for the {{ orientation_name }} orientation is "
                    "still unpaid after {{ unpaid_days }} days. {{ reached_line }}\n\n"
                    "Member: {{ member_name }}\n"
                    "Orientation: {{ orientation_name }}, {{ owner_name }}\n"
                    "Amount: {{ bill_amount }}\n"
                    "Sent on: {{ billed_on }}\n\n"
                    "You can resend or cancel it from the Bookings tab: {{ bookings_url }}\n\n"
                    "Past Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ orientor_name }},</p>"
                    "<p>The bill you sent {{ member_name }} for the <strong>{{ orientation_name }}</strong> "
                    "orientation is still unpaid after {{ unpaid_days }} days. {{ reached_line }}</p>"
                    "<p>Member: {{ member_name }}<br>"
                    "Orientation: {{ orientation_name }}, {{ owner_name }}<br>"
                    "Amount: <strong>{{ bill_amount }}</strong><br>"
                    "Sent on: {{ billed_on }}</p>"
                    "<p>You can resend or cancel it from the Bookings tab.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ bookings_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Open Bookings</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.late_fee_waived — an unpaid late cancellation fee was forgiven (#456, part 3).
    # Who waived it is deliberately not named; the member learns the fee is gone and that
    # they can book again, with the owner page as the one call to action.
    "billing.late_fee_waived": EventCopy(
        placeholders=("member_name", "fee_amount", "fee_item", "fee_url", "owner_url"),
        sample_context={
            "member_name": "Robin Vale",
            "fee_amount": "$15.00",
            "fee_item": "CNC Router reservation, Sat Sep 12",
            "fee_url": "https://pastlives.example/late-fees/12/",
            "owner_url": "https://pastlives.example/reservations/cnc-router/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Late cancellation fee waived",
                body_text=(
                    "Your {{ fee_amount }} late cancellation fee for the {{ fee_item }} was waived. You can book again."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Your late cancellation fee was waived",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "Your {{ fee_amount }} late cancellation fee was waived. There is nothing to pay.\n\n"
                    "For: {{ fee_item }}\n\n"
                    "You can book orientations and equipment again: {{ owner_url }}\n\n"
                    "See the fee: {{ fee_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>Your <strong>{{ fee_amount }}</strong> late cancellation fee was waived. "
                    "There is nothing to pay.</p>"
                    '<p>For: <a href="{{ fee_url }}">{{ fee_item }}</a></p>'
                    "<p>You can book orientations and equipment again.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ owner_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Book Again</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.payout_failed_admin — Stripe rejected an instructor or orientor payout transfer
    # (#662). Once per share; the send job retries daily and the Reconciliation tab flags it.
    "billing.payout_failed_admin": EventCopy(
        placeholders=("payee_name", "item_title", "amount", "failure_reason", "counted_note", "admin_url"),
        sample_context={
            "counted_note": "plfog retries it daily. If it still fails when its month is snapshotted, it is owed by hand.",
            "payee_name": "Renee Marsh",
            "item_title": "Intro to Wheel Throwing",
            "amount": "$42.00",
            "failure_reason": "The account needs verification.",
            "admin_url": "https://pastlives.example/billing/admin/dashboard/?tab=reconciliation",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A payout transfer failed",
                body_text="Stripe rejected the {{ amount }} share to {{ payee_name }} for {{ item_title }}. {{ counted_note }}",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A payout transfer failed",
                body_text=(
                    "Stripe rejected a payout transfer.\n\n"
                    "Payee: {{ payee_name }}\n"
                    "For: {{ item_title }}\n"
                    "Share: {{ amount }}\n"
                    "Stripe's reason: {{ failure_reason }}\n\n"
                    "{{ counted_note }}\n\n"
                    "Reconciliation: {{ admin_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Stripe rejected a payout transfer.</p>"
                    "<p>Payee: {{ payee_name }}<br>For: {{ item_title }}<br>Share: {{ amount }}<br>"
                    "Stripe's reason: {{ failure_reason }}</p>"
                    "<p>{{ counted_note }}</p>"
                    '<p><a href="{{ admin_url }}">Open Reconciliation</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.tour_credit_owed_admin — a tour or referral credit waits for an admin to pick money or credit (#1311,
    # #1896). In the 8 AM digest each morning until it is settled on the Credits tab.
    "billing.tour_credit_owed_admin": EventCopy(
        placeholders=("earner_name", "line_text", "admin_url"),
        sample_context={
            "earner_name": "Renee Marsh",
            "line_text": "Tour credit: toured Olivia V., joined Nov 30",
            "admin_url": "https://pastlives.example/billing/admin/reconciliation/tour-credit/1/",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A tour or referral credit is waiting for your choice",
                body_text="Choose how {{ earner_name }} gets it: money or credit. {{ line_text }}.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A tour or referral credit is waiting for your choice",
                body_text=(
                    "Choose how {{ earner_name }} gets it on the Credits tab: money or credit.\n\n"
                    "{{ line_text }}.\n\n"
                    "Credits: {{ admin_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Choose how {{ earner_name }} gets it on the Credits tab: money or credit.</p>"
                    "<p>{{ line_text }}.</p>"
                    '<p><a href="{{ admin_url }}">Open Credits</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.payouts_invite — the first share a payee earns while not set up for payouts
    # (#662). Once per member; the call to action is Settings, Payouts.
    "billing.payouts_invite": EventCopy(
        placeholders=("member_name", "item_title", "amount", "setup_url", "this_share", "earned_when", "each_share"),
        sample_context={
            "member_name": "Dana Okafor",
            "item_title": "Intro to Wheel Throwing",
            "amount": "$42.00",
            "setup_url": "https://pastlives.example/settings/?tab=payouts",
            "this_share": "It is paid at the end of the month, as usual.",
            "earned_when": "you teach",
            "each_share": "your share of each paid class or orientation reaches your bank 48 hours after it starts",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="Get paid a few days after {{ earned_when }}",
                body_text=(
                    "You earned {{ amount }} for {{ item_title }}. Set up payouts and future shares reach "
                    "your bank 48 hours after {{ earned_when }}."
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="Get paid a few days after {{ earned_when }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You earned {{ amount }} for {{ item_title }}. {{ this_share }}\n\n"
                    "Set up payouts once, in about five minutes on Stripe's page, and from then on {{ each_share }}.\n\n"
                    "Set up payouts: {{ setup_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>You earned <strong>{{ amount }}</strong> for {{ item_title }}. "
                    "{{ this_share }}</p>"
                    "<p>Set up payouts once, in about five minutes on Stripe's page, and from then on "
                    "{{ each_share }}.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ setup_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "Set Up Payouts</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.tour_credit_earned — someone the member toured or referred joined (#1311). Once per credit;
    # the link is Settings, Payouts.
    "billing.tour_credit_earned": EventCopy(
        placeholders=("member_name", "credit_label", "new_member_name", "amount", "payouts_url"),
        sample_context={
            "member_name": "Dana Okafor",
            "credit_label": "tour credit",
            "new_member_name": "Olivia V.",
            "amount": "$50",
            "payouts_url": "https://pastlives.example/settings/?tab=payouts",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="You earned a {{ amount }} {{ credit_label }}",
                body_text="You earned a {{ amount }} {{ credit_label }}: {{ new_member_name }} joined Past Lives.",
            ),
            Channel.PUSH: ChannelCopy(
                subject="You earned a {{ amount }} {{ credit_label }}",
                body_text="{{ new_member_name }} joined Past Lives.",
            ),
            Channel.EMAIL: ChannelCopy(
                subject="You earned a {{ amount }} {{ credit_label }}",
                body_text=(
                    "Hi {{ member_name }},\n\n"
                    "You earned a {{ amount }} {{ credit_label }}: {{ new_member_name }} joined Past Lives.\n\n"
                    "Your payouts: {{ payouts_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>Hi {{ member_name }},</p>"
                    "<p>You earned a <strong>{{ amount }} {{ credit_label }}</strong>: "
                    "{{ new_member_name }} joined Past Lives.</p>"
                    '<p style="text-align:center;margin:24px 0 8px;"><a href="{{ payouts_url }}" '
                    'style="display:inline-block;padding:12px 28px;background-color:#EEB44B;color:#092E4C;'
                    'font-size:14px;font-weight:700;text-decoration:none;border-radius:6px;">'
                    "See Your Payouts</a></p>"
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # billing.payout_reversal_failed_admin — a refund's sent share could not be taken back (#662, part 3).
    "billing.payout_reversal_failed_admin": EventCopy(
        placeholders=("payee_name", "item_title", "amount", "failure_reason", "admin_url"),
        sample_context={
            "payee_name": "Renee Marsh",
            "item_title": "Intro to Wheel Throwing",
            "amount": "$60.00",
            "failure_reason": "The connected account has insufficient funds.",
            "admin_url": "https://pastlives.example/billing/admin/dashboard/?tab=reconciliation",
        },
        channels={
            Channel.IN_APP: ChannelCopy(
                subject="A share could not be taken back",
                body_text=(
                    "Taking {{ payee_name }}'s share back for a {{ amount }} refund of {{ item_title }} did not "
                    "happen: {{ failure_reason }}"
                ),
            ),
            Channel.EMAIL: ChannelCopy(
                subject="A share could not be taken back",
                body_text=(
                    "An admin chose to take a payee's share back after a refund, and it did not happen.\n\n"
                    "Payee: {{ payee_name }}\n"
                    "For: {{ item_title }}\n"
                    "Refund: {{ amount }}\n"
                    "Why: {{ failure_reason }}\n\n"
                    "If Stripe refused it, Past Lives covers the refund and the line is flagged on Reconciliation.\n\n"
                    "Reconciliation: {{ admin_url }}\n\nPast Lives Makerspace"
                ),
                body_html=(
                    "<p>An admin chose to take a payee's share back after a refund, and it did not happen.</p>"
                    "<p>Payee: {{ payee_name }}<br>For: {{ item_title }}<br>Refund: {{ amount }}<br>"
                    "Why: {{ failure_reason }}</p>"
                    "<p>If Stripe refused it, Past Lives covers the refund and the line is flagged on Reconciliation.</p>"
                    '<p><a href="{{ admin_url }}">Open Reconciliation</a></p>'
                    "<p>Past Lives Makerspace</p>"
                ),
            ),
        },
    ),
    # Cubby rentals (#978). The emails ship as structural bodies (membership/emails/cubby_*), so
    # this copy is the catalogue's documentation and the fallback for the bell row.
    **{
        key: EventCopy(
            placeholders=("cubby_label", "unit_name", "guild_name", "amount", "cubby_url"),
            sample_context={
                "cubby_label": "B3",
                "unit_name": "Glaze Wall",
                "guild_name": "Ceramics Guild",
                "amount": "$22",
                "cubby_url": "https://pastlives.example/guilds/ceramics/?tab=cubbies",
            },
            channels={
                Channel.IN_APP: ChannelCopy(subject=subject, body_text=body),
                Channel.EMAIL: ChannelCopy(
                    subject=subject,
                    body_text=body + "\n\nYour cubby: {{ cubby_url }}\n\nPast Lives Makerspace",
                    body_html="<p>" + body + '</p><p><a href="{{ cubby_url }}">See Your Cubby</a></p>',
                ),
            },
        )
        for key, subject, body in (
            (
                "cubbies.rented",
                "{{ cubby_label }} is yours",
                "You're renting cubby {{ cubby_label }} on the {{ unit_name }} in the {{ guild_name }} "
                "for {{ amount }} a month.",
            ),
            (
                "cubbies.payment_failed",
                "Your cubby payment didn't go through",
                "We tried to charge your card {{ amount }} for {{ cubby_label }} and it was declined. "
                "Update your card to keep it.",
            ),
            (
                "cubbies.rental_ended",
                "Your rental of {{ cubby_label }} has ended",
                "Cubby {{ cubby_label }} on the {{ unit_name }} is no longer yours, and you won't be charged again.",
            ),
            (
                "cubbies.rental_refunded",
                "You've been refunded for {{ cubby_label }}",
                "{{ cubby_label }} wasn't free by the time your payment went through, so we refunded your {{ amount }}.",
            ),
            (
                "cubbies.waitlist_opened",
                "A cubby just opened at {{ guild_name }}",
                "Cubby {{ cubby_label }} on the {{ unit_name }} is open. Whoever rents it first gets it.",
            ),
        )
    },
    # Cubby rentals for the guild's lead and staff (#979), sent in copy mode from
    # membership.cubby_rentals._emit_staff. Past Due's email waits for the 8 AM digest.
    **{
        key: EventCopy(
            placeholders=(
                "cubby_label",
                "unit_name",
                "guild_name",
                "member_name",
                "amount",
                "reason_line",
                "rentals_url",
            ),
            sample_context={
                "cubby_label": "A3",
                "unit_name": "Glaze Wall",
                "guild_name": "Ceramics Guild",
                "member_name": "Jane Doe",
                "amount": "$20 a month",
                "reason_line": " The reason given: Moving to the bigger cubby by the kiln.",
                "rentals_url": "https://pastlives.example/guilds/7/cubbies/rentals/",
            },
            channels={
                Channel.IN_APP: ChannelCopy(subject=subject, body_text=body),
                Channel.EMAIL: ChannelCopy(
                    subject=subject,
                    body_text=body + "\n\nRentals: {{ rentals_url }}\n\nPast Lives Makerspace",
                    body_html="<p>" + body + '</p><p><a href="{{ rentals_url }}">See the Rentals</a></p>',
                ),
            },
        )
        for key, subject, body in (
            (
                "cubbies.rental_started",
                "{{ member_name }} has {{ cubby_label }}",
                "{{ member_name }} has cubby {{ cubby_label }} on the {{ unit_name }} in the {{ guild_name }}, "
                "{{ amount }}.",
            ),
            (
                "cubbies.rental_past_due",
                "{{ cubby_label }} is past due",
                "{{ member_name }}'s monthly payment for cubby {{ cubby_label }} on the {{ unit_name }} didn't go "
                "through. Stripe tries the card again; if it never goes through, the rental ends.",
            ),
            (
                "cubbies.staff_rental_ended",
                "Clear {{ cubby_label }}'s shelf",
                "{{ member_name }}'s rental of cubby {{ cubby_label }} on the {{ unit_name }} has ended."
                "{{ reason_line }} Clear the shelf so the next member can move in.",
            ),
            (
                "cubbies.rental_unfollowable",
                "{{ cubby_label }}'s subscription changed on Stripe",
                "{{ cubby_label }}'s subscription was changed on Stripe to something the portal can't follow. "
                "Change it back on Stripe, or end the rental.",
            ),
        )
    },
}


# --- Generated fallback for every other registered event ----------------------


def _generic_copy(event: EventType) -> EventCopy:
    """A serviceable default for an event with no curated copy.

    Uses the event's ``label`` as the subject and its ``description`` as the body,
    with a single documented ``{{ member_name }}`` greeting placeholder so the
    catalogue is exhaustive and previewable without bespoke authoring for the
    long tail of operational events.

    Discord gets its OWN greeting-free copy (label + description). Discord is a
    broadcast channel — there is no recipient to greet — so it must never
    inherit the email greeting via the ``copy_for`` fallback (that once posted
    "Hi [missing: member_name]" into a guild's channel).
    """
    placeholders = ("member_name",)
    sample = {"member_name": "Robin Vale"}
    in_app = ChannelCopy(subject=event.label, body_text=event.description)
    email = ChannelCopy(
        subject=event.label,
        body_text=f"Hi {{{{ member_name }}}},\n\n{event.description}\n\nPast Lives Makerspace",
        body_html=f"<p>Hi {{{{ member_name }}}},</p><p>{event.description}</p><p>Past Lives Makerspace</p>",
    )
    discord = ChannelCopy(subject=event.label, body_text=event.description)
    return EventCopy(
        placeholders=placeholders,
        sample_context=sample,
        channels={Channel.IN_APP: in_app, Channel.EMAIL: email, Channel.DISCORD: discord},
    )


def event_copy(event_key: str) -> EventCopy:
    """The :class:`EventCopy` (curated or generated) for ``event_key``.

    Raises:
        KeyError: If ``event_key`` is not a registered event (fails loudly).
    """
    event = get_event(event_key)
    if event_key in _CURATED:
        return _CURATED[event_key]
    return _generic_copy(event)


def placeholders_for(event_key: str) -> tuple[str, ...]:
    """The documented merge-field names ``event_key`` exposes."""
    return event_copy(event_key).placeholders


def sample_context_for(event_key: str) -> dict[str, str]:
    """The preview sample context for ``event_key`` (placeholder → example value)."""
    return dict(event_copy(event_key).sample_context)


def default_copy_for(event_key: str, channel: Channel) -> ChannelCopy:
    """The default copy for ``event_key`` on ``channel`` (curated or generated)."""
    return event_copy(event_key).copy_for(channel)


def seedable_rows() -> list[tuple[str, Channel, ChannelCopy]]:
    """Every ``(event_key, channel, default_copy)`` the seed command should create.

    One row per (registered event × :data:`COPY_CHANNELS`). The catalogue is
    exhaustive: every event the registry knows gets seeded copy on every authored
    channel, whether curated or generated.
    """
    rows: list[tuple[str, Channel, ChannelCopy]] = []
    for event in all_events():
        copy = event_copy(event.key)
        for channel in COPY_CHANNELS:
            rows.append((event.key, channel, copy.copy_for(channel)))
    return rows
