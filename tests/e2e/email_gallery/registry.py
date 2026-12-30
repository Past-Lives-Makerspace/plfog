"""The registry of every email the app can send — the gallery's source of truth.

Two families feed the copy-review gallery:

1. **Notification-spine events** (family 1) — derived from ``core.events.registry``,
   not hand-listed, so the long tail is automatic. An event whose email actually
   ships as a *structural template* (via ``emit_with_email_shell`` / a per-channel
   EMAIL override) is deduped into its structural entry — the DB copy for those
   keys is only the in-app/Discord body and publishing it would show copy that
   never ships. The dedup check runs BEFORE the EMAIL-off classification:
   ``tab_charge_failed`` has member EMAIL default OFF yet its email ships to
   admins via the ``charge_failed_admin`` template.
2. **Structural template pairs + specials** (family 2) — :data:`STRUCTURAL_EMAILS`,
   a hand-authored list covering every ``.txt``/``.html`` template pair, the two
   special renderers (release email, announcement composer), the allauth trio, and
   the inline-string ``find_account`` email.

Two completeness guards (enforced by the NON-gated spec in
``tests/core/email_gallery_completeness_spec.py``, so normal CI fails on an
unregistered new email):

* **Guard 1** — :func:`discover_template_pairs` (filesystem scan of the email
  template dirs) must be a subset of :func:`registered_template_pairs`.
* **Guard 2** — :func:`discover_inline_sends` (an AST lint over every direct
  ``core.email.send`` call site) must only find ``trigger_kind`` values that are
  registered or explicitly allowlisted with a reason.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from core.events.copy import audience_description
from core.events.registry import Channel, ChannelDefault, EventType, all_events

REPO_ROOT = Path(__file__).resolve().parents[3]


class Renderer(str, Enum):
    """How a gallery entry's email is rendered."""

    SPINE_COPY = "spine_copy"  # resolved_copy → render_copy → wrap_email_html (the emit() path)
    SHELL_TEMPLATE = "shell_template"  # email_shell_message over a .txt/.html pair (the send path)
    WELCOME = "welcome"  # classes.emails._welcome_email_bodies (instructor-authored)
    RELEASE = "release"  # core.release_email.render_release_email
    ANNOUNCEMENT = "announcement"  # membership.models.build_announcement_email_html
    ALLAUTH = "allauth"  # adapter.render_mail over account/email/<prefix>_*
    INLINE_STRING = "inline_string"  # f-string body reproduced from the send site (text-only)


@dataclass(frozen=True)
class GalleryEmail:
    """One email card in the gallery.

    Args:
        key: Stable id (event key or template basename) — the card anchor + dedup key.
        name: Human title shown on the card.
        section: One of :data:`SECTIONS` (sidebar group).
        renderer: Which render path builds this card.
        trigger_note: Plain-language "Sent when… Goes to…".
        edit_pointer: Where a reviewer edits this copy (Site Settings vs template path).
        audience: Who receives it (hand-written for structural; derived for spine).
        event_keys: ALL spine event keys whose EMAIL this entry renders (dedup; may be >1).
        text_template / html_template: The structural shell templates (SHELL_TEMPLATE).
        template_prefix: The allauth prefix (``account/email/<prefix>``).
        context_builder: Name of the builder callable in ``context.py``.
    """

    key: str
    name: str
    section: str
    renderer: Renderer
    trigger_note: str
    edit_pointer: str
    audience: str = ""
    event_keys: frozenset[str] = field(default_factory=frozenset)
    text_template: str | None = None
    html_template: str | None = None
    template_prefix: str | None = None
    context_builder: str | None = None


# The section that leads the page: opt-in notification emails. These events default their
# EMAIL channel OFF, so only members who opt in receive them — but an email IS sent (the
# generic notification copy), so it belongs in the gallery, not the "No email" note. Kept
# first so reviewers see the newly surfaced emails, and the "what changed" callout, up top.
OPT_IN_SECTION = "Opt-in notification emails"

# Sidebar order. The closing "No email is sent" note-section is appended after these.
SECTIONS: list[str] = [
    OPT_IN_SECTION,
    "Classes",
    "Teaching",
    "Guilds & Orientations",
    "Billing",
    "Membership & Account",
    "Voting",
    "Events",
    "Announcements & Release",
    "System/Auth",
]

NO_EMAIL_SECTION = "No email is sent"

# Registry category → gallery section, for the derived spine cards.
_CATEGORY_SECTIONS: dict[str, str] = {
    "Classes": "Classes",
    "Teaching": "Teaching",
    "Guilds": "Guilds & Orientations",
    "Orientations": "Guilds & Orientations",
    "Billing": "Billing",
    "Membership": "Membership & Account",
    "Spaces & Equipment": "Membership & Account",
    "Your requests": "Membership & Account",  # feedback.request_updated (#693)
    "Kiln tickets": "Guilds & Orientations",  # kiln.crew_replied / kiln.maker_replied (#691)
    "Tours": "Guilds & Orientations",  # facility tours booked like an orientation (#948)
    "Voting": "Voting",
    "Events": "Events",
    "Announcements": "Announcements & Release",
    # The member wiki's two spine emails: a report to a guild's leadership, and the
    # verification note back to the people who wrote the page.
    "Wiki": "Guilds & Orientations",
}


def _tpl(app_dir: str, base: str) -> str:
    return f"Template in code (templates/{app_dir}/{base}.{{txt,html}})"


STRUCTURAL_EMAILS: list[GalleryEmail] = [
    # --- Classes ---------------------------------------------------------------
    GalleryEmail(
        key="confirmation",
        name="Registration confirmed",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a class registration is confirmed — on payment success for a paid class, "
            "immediately on submit for a free one. Goes to the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "confirmation"),
        audience="The registrant (member or guest).",
        event_keys=frozenset({"registration_confirmed"}),
        text_template="classes/emails/confirmation.txt",
        html_template="classes/emails/confirmation.html",
        context_builder="confirmation_context",
    ),
    GalleryEmail(
        key="class_gift",
        name="Gift a class (to the recipient)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent in place of the confirmation when a gifted seat is confirmed (#1490 part 6): who gave it, "
            "their note, the class's photo, when, where, what to bring and Manage Registration. No price."
        ),
        edit_pointer=_tpl("classes/emails", "gift"),
        audience="The recipient, who takes the seat; they may have no account.",
        event_keys=frozenset({"registration_confirmed"}),
        text_template="classes/emails/gift.txt",
        html_template="classes/emails/gift.html",
        context_builder="class_gift_context",
    ),
    GalleryEmail(
        key="class_gifted_seat",
        name="Gift a Class seat (to the person given it)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an instructor or admin gives someone a free seat with Gift a Class (#1703): who gave it, "
            "when, where, what to bring and Finish Your Registration. No price. The finish retry resends it."
        ),
        edit_pointer=_tpl("classes/emails", "gifted"),
        audience="The person given the seat; they may have no account.",
        event_keys=frozenset({"classes.gifted_seat"}),
        text_template="classes/emails/gifted.txt",
        html_template="classes/emails/gifted.html",
        context_builder="class_gifted_seat_context",
    ),
    GalleryEmail(
        key="class_order_receipt",
        name="Class order receipt (to the buyer)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent once when an order of seats is paid or confirmed: each person, and the credit, code and card parts.",
        edit_pointer=_tpl("classes/emails", "order_receipt"),
        audience="The buyer, signed in or not.",
        event_keys=frozenset({"classes.order_receipt"}),
        text_template="classes/emails/order_receipt.txt",
        html_template="classes/emails/order_receipt.html",
        context_builder="class_order_receipt_context",
    ),
    GalleryEmail(
        key="welcome",
        name="Class welcome (instructor-authored)",
        section="Classes",
        renderer=Renderer.WELCOME,
        trigger_note=(
            "Sent right after the confirmation when the instructor has written and enabled a welcome "
            "email for their class. The subject and body are the instructor's own words; the shell and "
            "session details around them are the app's. Goes to each newly confirmed registrant."
        ),
        edit_pointer=(
            "Instructor-authored per class (Teach → class → Emails); "
            "shell in templates/classes/emails/welcome.{txt,html}"
        ),
        audience="Each newly confirmed registrant of that class.",
        context_builder="welcome_context",
    ),
    GalleryEmail(
        key="waitlist_joined",
        name="Added to the waitlist",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when someone joins a sold-out class's waitlist. Tells them their position and what "
            "happens if a spot opens. Goes to the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "waitlist_joined"),
        audience="The waitlisted registrant.",
        event_keys=frozenset({"waitlist_confirmed"}),
        text_template="classes/emails/waitlist_joined.txt",
        html_template="classes/emails/waitlist_joined.html",
        context_builder="waitlist_joined_context",
    ),
    GalleryEmail(
        key="waitlist_spot_opened",
        name="A waitlist spot opened",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a confirmed registration cancels or refunds and the next waitlisted person is "
            "promoted. Carries the claim link and the claim window. Goes to the next member in line."
        ),
        edit_pointer=_tpl("classes/emails", "waitlist_spot_opened"),
        audience="The next member in line on the waitlist.",
        event_keys=frozenset({"waitlist_spot_available"}),
        text_template="classes/emails/waitlist_spot_opened.txt",
        html_template="classes/emails/waitlist_spot_opened.html",
        context_builder="waitlist_spot_opened_context",
    ),
    GalleryEmail(
        key="promoted",
        name="Added from the waitlist (no balance)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when staff hand-pick a waitlisted person into a class and nothing is owed — a free "
            "class, or staff chose Not Now on the payment link (the seat is held either way). Goes to "
            "the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "promoted"),
        audience="The promoted registrant (member or guest).",
        event_keys=frozenset({"waitlist_promoted"}),
        text_template="classes/emails/promoted.txt",
        html_template="classes/emails/promoted.html",
        context_builder="promoted_context",
    ),
    GalleryEmail(
        key="promoted_pay",
        name="Added from the waitlist (payment link)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when staff promote someone into a paid class and choose to send (or later re-send) "
            "the payment link. Carries the amount due and the pay page link; the seat is held without "
            "payment. Goes to the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "promoted_pay"),
        audience="The promoted registrant who still owes for the class.",
        event_keys=frozenset({"waitlist_promoted_pay"}),
        text_template="classes/emails/promoted_pay.txt",
        html_template="classes/emails/promoted_pay.html",
        context_builder="promoted_pay_context",
    ),
    GalleryEmail(
        key="removed",
        name="Removed by staff (seat or waitlist)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when staff remove a registrant from a class roster or waitlist. One template pair, "
            "forked on whether they held a seat — the waitlist variant carries no seat or refund "
            "language. Goes to the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "removed"),
        audience="The removed registrant (member or guest).",
        event_keys=frozenset({"registration_removed"}),
        text_template="classes/emails/removed.txt",
        html_template="classes/emails/removed.html",
        context_builder="removed_context",
    ),
    GalleryEmail(
        key="moved",
        name="Moved to another class",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when staff reassign a registrant from one class to another, from either the teaching "
            "portal roster or the admin registrations tab. Names both classes and carries the new "
            "schedule. Goes to the registrant's email address; a cancelled row is moved silently."
        ),
        edit_pointer=_tpl("classes/emails", "moved"),
        audience="The moved registrant (member or guest).",
        event_keys=frozenset({"registration_moved"}),
        text_template="classes/emails/moved.txt",
        html_template="classes/emails/moved.html",
        context_builder="moved_context",
    ),
    GalleryEmail(
        key="new_dates",
        name="Your class has new dates",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when the instructor moves, adds or removes a date on a live class they teach (#1186). "
            "Every seat holder gets it once per change, with the old and new dates. Goes to the "
            "registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "new_dates"),
        audience="Every seat holder on the class (member or guest).",
        event_keys=frozenset({"class_rescheduled"}),
        text_template="classes/emails/new_dates.txt",
        html_template="classes/emails/new_dates.html",
        context_builder="new_dates_context",
    ),
    GalleryEmail(
        key="eventbrite_finish",
        name="Finish registering (Eventbrite booking)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once for each ticket bought on Eventbrite, as the order lands. Links to the "
            "registration page to sign the waiver, answer the class questions and make an account. "
            "A second seat under the buyer's email goes to the buyer with a note to pass it on."
        ),
        edit_pointer=_tpl("classes/emails", "eventbrite_finish"),
        audience="Each Eventbrite ticket holder, or the buyer for a shared email seat.",
        event_keys=frozenset({"classes.eventbrite_finish_registration"}),
        text_template="classes/emails/eventbrite_finish.txt",
        html_template="classes/emails/eventbrite_finish.html",
        context_builder="eventbrite_finish_context",
    ),
    GalleryEmail(
        key="duplicate_payment_alert",
        name="Duplicate payment alert (admin)",
        section="Classes",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a promoted registrant's online balance payment lands AFTER the row was already "
            "settled (staff marked it paid, or an earlier payment landed first) — a refund is owed. "
            "Goes to the admin notification addresses."
        ),
        edit_pointer="Text authored in code (classes/emails.py::send_duplicate_payment_alert)",
        audience="Every Admin (always emailed).",
        event_keys=frozenset({"classes.duplicate_payment_alert"}),
        context_builder="duplicate_payment_alert_context",
    ),
    GalleryEmail(
        key="class_registration_admin_notice",
        name="New class registration (admin copy)",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent at once when someone registers for a class (a confirmed paid or free signup). The "
            "Admins' own copy of the instructor's notice: who registered, what they paid and how full the "
            "class is. Each Admin's Email switch for New class registration decides."
        ),
        edit_pointer=_tpl("classes/emails", "admin_new_registration"),
        audience="Every Admin whose Email switch for New class registration is on.",
        event_keys=frozenset({"class_registration_admin_notice"}),
        text_template="classes/emails/admin_new_registration.txt",
        html_template="classes/emails/admin_new_registration.html",
        context_builder="class_registration_admin_notice_context",
    ),
    GalleryEmail(
        key="registration_resume_link",
        name="Your signup for this class (resume link)",
        section="Classes",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when somebody POSTs the register form with an email address that already has a "
            "signup for that class, from a browser that cannot be tied to it. The link goes to the "
            "address on file and the page that asked is told nothing, so knowing a person's email is "
            "not enough to reach their booking. Throttled to one per registration per 15 minutes."
        ),
        edit_pointer="Text authored in code (classes/emails.py::send_registration_resume_link)",
        audience="The registrant, at the address on their registration.",
        context_builder="registration_resume_link_context",
    ),
    GalleryEmail(
        key="eventbrite_rules_failed",
        name="Your class was not listed on Eventbrite",
        section="Classes",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a class with Submit to Eventbrite ticked goes live (or is synced again) and fails "
            "Eventbrite's selling rules: nothing is sent to Eventbrite and the class's sync state reads "
            "Failed. Once per failure: a retry that finds the same problems sends nothing (#725)."
        ),
        edit_pointer="Text authored in code (classes/emails.py::eventbrite_rules_failed_email)",
        audience="The class's instructor, at their primary email.",
        context_builder="eventbrite_rules_failed_context",
    ),
    GalleryEmail(
        key="orphaned_class_payment_alert",
        name="Class payment needs a decision (admin)",
        section="Classes",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a class Checkout page left open on a cancelled registration is finally paid, "
            "and the seat has since gone to a newer signup for the same person — the payment cannot be "
            "applied, so somebody has to refund it or re-seat them. Goes to the admin notification addresses."
        ),
        edit_pointer="Text authored in code (classes/emails.py::send_orphaned_payment_alert)",
        audience="Every Admin (always emailed).",
        event_keys=frozenset({"classes.orphaned_payment_alert"}),
        context_builder="orphaned_class_payment_alert_context",
    ),
    GalleryEmail(
        key="class_credit_short_alert",
        name="Class payment short of its credit (billing)",
        section="Classes",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a class Checkout is paid after the credit or gift code it planned was released and "
            "spent elsewhere, so the seat is confirmed with money still owed. The same event carries the "
            "alert for a Stripe dashboard refund of a several-seat order that cannot be split between the "
            "seats. Goes to the Billing Administrators."
        ),
        edit_pointer="Text authored in code (classes/emails.py::send_credit_short_alert, send_refund_split_alert)",
        audience="Holders of the Billing Administrator capability (always emailed).",
        event_keys=frozenset({"classes.billing_review_alert"}),
        context_builder="class_credit_short_alert_context",
    ),
    GalleryEmail(
        key="reminder",
        name="Class reminder",
        section="Classes",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent 24 hours before each session a person is registered for. Goes to the registrant's email address."
        ),
        edit_pointer=_tpl("classes/emails", "reminder"),
        audience="The registrant, per upcoming session.",
        event_keys=frozenset({"class_reminder"}),
        text_template="classes/emails/reminder.txt",
        html_template="classes/emails/reminder.html",
        context_builder="reminder_context",
    ),
    # --- Teaching --------------------------------------------------------------
    GalleryEmail(
        key="instructor_new_registration",
        name="New registration (instructor notice)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when someone registers for a class. Goes to the class's instructor. Admins get "
            "their own copy, the New class registration card under Classes."
        ),
        edit_pointer=_tpl("classes/emails", "instructor_new_registration"),
        audience="The class's instructor.",
        event_keys=frozenset({"instructor_new_registration"}),
        text_template="classes/emails/instructor_new_registration.txt",
        html_template="classes/emails/instructor_new_registration.html",
        context_builder="instructor_new_registration_context",
    ),
    GalleryEmail(
        key="review_request",
        name="Class review request (reviewer)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "No longer sent on its own (#894): the request reaches reviewers as a line in the 8 AM "
            "staff digest. Was sent when an instructor submitted a class for review, to the category's "
            "guild lead and the staff marked Class Reviewer (or the CMS Administrators when the category "
            "has no guild lead)."
        ),
        edit_pointer=_tpl("classes/emails", "review_request"),
        audience="The guild's lead + Class Reviewers, or the CMS Administrators for lead-less categories.",
        event_keys=frozenset({"class_review_requested"}),
        text_template="classes/emails/review_request.txt",
        html_template="classes/emails/review_request.html",
        context_builder="review_request_context",
    ),
    GalleryEmail(
        key="staff_digest",
        name="Staff request digest (8 AM)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent at 8 AM Pacific to each staff member with requests still waiting on them (class "
            "reviews and the other staff requests) or updates since the last email (new members, "
            "equipment reservations, instructor codes): one line each, grouped under "
            "the event's name. A request decided before 8 AM is left out, and nobody gets an empty "
            "email. At most one a day."
        ),
        edit_pointer="Template in code (templates/core/emails/staff_digest.{txt,html})",
        audience="Each staff member with an open request or an update, whose Email switch for it is on.",
        text_template="core/emails/staff_digest.txt",
        html_template="core/emails/staff_digest.html",
        context_builder="staff_digest_context",
    ),
    GalleryEmail(
        key="staff_digest_updates",
        name="Staff updates digest (8 AM)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "The same 8 AM email on a morning with only updates and no requests (#894): new members "
            "and equipment reservations. One line each, grouped under the event's name. "
            "A morning with requests too lists the requests first and adds the updates below them."
        ),
        edit_pointer="Template in code (templates/core/emails/staff_digest.{txt,html})",
        audience="Each Admin or equipment manager whose Email switch for that update is on.",
        text_template="core/emails/staff_digest.txt",
        html_template="core/emails/staff_digest.html",
        context_builder="staff_digest_updates_context",
    ),
    GalleryEmail(
        key="review_submitted_instructor",
        name="Your class is in review (instructor explainer)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an instructor submits a class for review — explains what happens next. "
            "Goes to the submitting instructor."
        ),
        edit_pointer=_tpl("classes/emails", "review_submitted_instructor"),
        audience="The submitting instructor.",
        event_keys=frozenset({"class_review_requested"}),
        text_template="classes/emails/review_submitted_instructor.txt",
        html_template="classes/emails/review_submitted_instructor.html",
        context_builder="review_submitted_instructor_context",
    ),
    GalleryEmail(
        key="review_decision",
        name="Review decision (instructor)",
        section="Teaching",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when any reviewer decides on a submitted class — approved and live, changes requested, "
            "or declined (the subject line varies by outcome; the gallery shows the approved outcome). "
            "Goes to the class's instructor."
        ),
        edit_pointer=_tpl("classes/emails", "review_decision"),
        audience="The class's instructor.",
        event_keys=frozenset({"instructor_class_approved", "instructor_changes_requested"}),
        text_template="classes/emails/review_decision.txt",
        html_template="classes/emails/review_decision.html",
        context_builder="review_decision_context",
    ),
    # --- Guilds & Orientations -------------------------------------------------
    GalleryEmail(
        key="orientation_request",
        name="Orientation request received",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member books a guild orientation slot — confirms the request landed and "
            "carries a tentative calendar invite. Goes to the requesting member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_request"),
        audience="The member who requested the orientation.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_request.txt",
        html_template="membership/emails/orientation_request.html",
        context_builder="orientation_member_context",
    ),
    GalleryEmail(
        key="orientation_confirmed",
        name="Orientation confirmed",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an orientor confirms the member's orientation request — carries a confirmed "
            "calendar invite. Goes to the requesting member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_confirmed"),
        audience="The member whose orientation was confirmed.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_confirmed.txt",
        html_template="membership/emails/orientation_confirmed.html",
        context_builder="orientation_member_context",
    ),
    GalleryEmail(
        key="orientation_declined",
        name="Orientation not confirmed",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an orientor declines the member's orientation request. Goes to the requesting member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_declined"),
        audience="The member whose request was declined.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_declined.txt",
        html_template="membership/emails/orientation_declined.html",
        context_builder="orientation_member_context",
    ),
    GalleryEmail(
        key="wiki_page_archived",
        name="Wiki page archived",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a guild lead or admin archives a wiki page. Goes to the member who wrote it, "
            "by name, with the remover's reason verbatim. Not sent when the page has no author "
            "(every seeded equipment stub)."
        ),
        edit_pointer=_tpl("membership/emails", "wiki_page_archived"),
        audience="The member named as the page's author.",
        text_template="membership/emails/wiki_page_archived.txt",
        html_template="membership/emails/wiki_page_archived.html",
        context_builder="wiki_page_archived_context",
    ),
    GalleryEmail(
        key="wiki_proposal_declined",
        name="Wiki safety page sent back",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a guild lead or admin sends a proposed safety page back for a change. "
            "Goes to the member who proposed it, with the reviewer's note and a link to their draft."
        ),
        edit_pointer=_tpl("membership/emails", "wiki_proposal_declined"),
        audience="The member who proposed the safety page.",
        text_template="membership/emails/wiki_proposal_declined.txt",
        html_template="membership/emails/wiki_proposal_declined.html",
        context_builder="wiki_proposal_declined_context",
    ),
    GalleryEmail(
        key="orientation_cancelled",
        name="Orientation cancelled",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a booked orientation is cancelled (by the member, the guild, or a cancelled "
            "slot) — retracts the calendar invite. Goes to the booked member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_cancelled"),
        audience="The member whose orientation was cancelled.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_cancelled.txt",
        html_template="membership/emails/orientation_cancelled.html",
        context_builder="orientation_member_context",
    ),
    GalleryEmail(
        key="orientation_moved",
        name="Orientation moved",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a leader moves a booking to another time with Move it now, or the member "
            "accepts a proposed time (#853). Shows the old and new time and carries an updated "
            "calendar invite. Goes to the booked member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_moved"),
        audience="The member whose orientation moved.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_moved.txt",
        html_template="membership/emails/orientation_moved.html",
        context_builder="orientation_moved_context",
    ),
    GalleryEmail(
        key="orientation_no_show",
        name="Orientation missed",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an orientor marks a booked orientation as a no-show (#1680). Names the late "
            "cancellation fee and links its pay page when the guild or equipment charges one. Goes to "
            "the booked member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_no_show"),
        audience="The member marked as missing their orientation.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_no_show.txt",
        html_template="membership/emails/orientation_no_show.html",
        context_builder="orientation_no_show_context",
    ),
    GalleryEmail(
        key="cubby_rented",
        name="Your cubby is rented",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent when a member's cubby rental becomes active, once its first monthly payment lands (#978). Links the cubby, the guild and Manage Payment.",
        edit_pointer=_tpl("membership/emails", "cubby_rented"),
        audience="The member renting the cubby.",
        event_keys=frozenset({"cubbies.rented"}),
        text_template="membership/emails/cubby_rented.txt",
        html_template="membership/emails/cubby_rented.html",
        context_builder="cubby_rented_context",
    ),
    GalleryEmail(
        key="fine_notice",
        name="Notice of a fine",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent once, when an officer sends a fine or an admin approves one (#1676). The member's 48 hours to contest it run from this send, and a fine whose notice did not go out does not stand.",
        edit_pointer=_tpl("membership/emails", "fine_notice"),
        audience="The member being fined.",
        event_keys=frozenset({"billing.fine_notice"}),
        text_template="membership/emails/fine_notice.txt",
        html_template="membership/emails/fine_notice.html",
        context_builder="fine_notice_context",
    ),
    GalleryEmail(
        key="fine_invoice",
        name="Invoice for a fine",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent once, when a fine's 48 hours end with nobody contesting it, or when a contested one is upheld or reduced (#1676). The button opens the fine's page, and Pay there opens Stripe Checkout.",
        edit_pointer=_tpl("membership/emails", "fine_invoice"),
        audience="The member being fined.",
        event_keys=frozenset({"billing.fine_invoice"}),
        text_template="membership/emails/fine_invoice.txt",
        html_template="membership/emails/fine_invoice.html",
        context_builder="fine_invoice_context",
    ),
    GalleryEmail(
        key="cubby_payment_failed",
        name="Cubby payment didn't go through",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent once per failed monthly charge of a cubby rental (#978), with Stripe's next try when there is one. Update Card opens the Stripe card page.",
        edit_pointer=_tpl("membership/emails", "cubby_payment_failed"),
        audience="The member renting the cubby.",
        event_keys=frozenset({"cubbies.payment_failed"}),
        text_template="membership/emails/cubby_payment_failed.txt",
        html_template="membership/emails/cubby_payment_failed.html",
        context_builder="cubby_payment_failed_context",
    ),
    GalleryEmail(
        key="cubby_rental_ended",
        name="Cubby rental ended",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent when a cubby rental's subscription ends: after a cancel at the end of the paid month, or after Stripe gives up on the card (#978).",
        edit_pointer=_tpl("membership/emails", "cubby_rental_ended"),
        audience="The member who rented the cubby.",
        event_keys=frozenset({"cubbies.rental_ended"}),
        text_template="membership/emails/cubby_rental_ended.txt",
        html_template="membership/emails/cubby_rental_ended.html",
        context_builder="cubby_rental_ended_context",
    ),
    GalleryEmail(
        key="cubby_rental_refunded",
        name="Cubby payment refunded",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent when a member paid for a cubby that was no longer free by the time the payment landed (#978): the subscription is cancelled and the payment refunded in full.",
        edit_pointer=_tpl("membership/emails", "cubby_rental_refunded"),
        audience="The member who paid.",
        event_keys=frozenset({"cubbies.rental_refunded"}),
        text_template="membership/emails/cubby_rental_refunded.txt",
        html_template="membership/emails/cubby_rental_refunded.html",
        context_builder="cubby_rental_refunded_context",
    ),
    GalleryEmail(
        key="cubby_waitlist_opened",
        name="A cubby opened (waitlist)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent when a cubby opens in a guild whose cubbies were all taken, to the member first on its waitlist, once (#980). A heads up, not a hold: Rent It Now opens the Cubbies tab, and whoever rents first gets it.",
        edit_pointer=_tpl("membership/emails", "cubby_waitlist_opened"),
        audience="The member first in line on the guild's cubby waitlist.",
        event_keys=frozenset({"cubbies.waitlist_opened"}),
        text_template="membership/emails/cubby_waitlist_opened.txt",
        html_template="membership/emails/cubby_waitlist_opened.html",
        context_builder="cubby_waitlist_opened_context",
    ),
    GalleryEmail(
        key="guild_staff_welcome",
        name="Welcome to Guild Staff Tools",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once in a person's life when they first become a guild lead or join a guild's staff "
            "(#1076). Maps their tools and the rule that guild business runs through the Member Portal."
        ),
        edit_pointer=_tpl("membership/emails", "guild_staff_welcome"),
        audience="The member just made a guild lead or staff member.",
        event_keys=frozenset({"guild_staff.welcome"}),
        text_template="membership/emails/guild_staff_welcome.txt",
        html_template="membership/emails/guild_staff_welcome.html",
        context_builder="guild_staff_welcome_context",
    ),
    GalleryEmail(
        key="permission_granted",
        name="Permission granted",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per permission when someone else turns on an admin capability, Instructor, the Admin "
            "role or a guild's Class Reviewer for the member (#1163); two in one save send two. Its card "
            "comes from AdminCapability.GUIDES. A grant to yourself sends nothing, except a self serve one "
            "(the next card)."
        ),
        edit_pointer=_tpl("membership/emails", "permission_granted"),
        audience="The member just granted the permission.",
        event_keys=frozenset({"permission.granted"}),
        text_template="membership/emails/permission_granted.txt",
        html_template="membership/emails/permission_granted.html",
        context_builder="permission_granted_context",
    ),
    GalleryEmail(
        key="permission_granted_self_serve",
        name="Permission granted (self serve)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member makes themselves a Tour Guide with Become a Tour Guide at the end of Give "
            "Tours' tutorial (#1278): the same email, worded as their own doing, with questions sent to an "
            'admin. Admins get nothing; the Activity Log shows "Made themselves a Tour Guide".'
        ),
        edit_pointer=_tpl("membership/emails", "permission_granted"),
        audience="The member who just made themselves a Tour Guide.",
        event_keys=frozenset({"permission.granted"}),
        text_template="membership/emails/permission_granted.txt",
        html_template="membership/emails/permission_granted.html",
        context_builder="permission_granted_self_serve_context",
    ),
    GalleryEmail(
        key="discord_reconnect",
        name="Reconnect Discord",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per member by manage.py nudge_discord_reconnect --send to an Active member whose "
            "Discord is linked but who is not on the server (#1239). Reconnect Discord starts the connect "
            "flow, which adds them with their roles."
        ),
        edit_pointer=_tpl("membership/emails", "discord_reconnect"),
        audience="The member linked to Discord but missing from the server.",
        event_keys=frozenset({"membership.discord_reconnect"}),
        text_template="membership/emails/discord_reconnect.txt",
        html_template="membership/emails/discord_reconnect.html",
        context_builder="discord_reconnect_context",
    ),
    GalleryEmail(
        key="guild_invite",
        name="Invited to join a guild",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per invite when a guild's lead, staff or an admin picks the member in the guild "
            "page's Invite panel (#1137). Join opens the guild page, whose invite banner joins in one tap; "
            "the link itself never joins anyone."
        ),
        edit_pointer=_tpl("membership/emails", "guild_invite"),
        audience="The member invited.",
        event_keys=frozenset({"guild.invited"}),
        text_template="membership/emails/guild_invite.txt",
        html_template="membership/emails/guild_invite.html",
        context_builder="guild_invite_context",
    ),
    GalleryEmail(
        key="council_notes_posted",
        name="Council Meeting notes posted",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per note to every active guild lead and staffer when a guild officer or an admin "
            "posts the Council Meeting's notes on Home's Guild Officers tab (#1359). An edit or a delete "
            "sends nothing. Read the Notes opens that tab."
        ),
        edit_pointer=_tpl("membership/emails", "council_notes_posted"),
        audience="Every active guild lead and staffer.",
        event_keys=frozenset({"council.notes_posted"}),
        text_template="membership/emails/council_notes_posted.txt",
        html_template="membership/emails/council_notes_posted.html",
        context_builder="council_notes_posted_context",
    ),
    GalleryEmail(
        key="guild_mailing_list_unsubscribed",
        name="Someone unsubscribed from a guild's mailing list",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per opt out to the guild's lead and staff when someone on the guild's mailing list with "
            "no account presses Unsubscribe on a guild email (#1763). See Your Mailing List opens the list in "
            "Guild Settings, where the address is tagged Unsubscribed."
        ),
        edit_pointer=_tpl("membership/emails", "guild_mailing_list_unsubscribed"),
        audience="The guild's lead and staff.",
        event_keys=frozenset({"guild.mailing_list_unsubscribed"}),
        text_template="membership/emails/guild_mailing_list_unsubscribed.txt",
        html_template="membership/emails/guild_mailing_list_unsubscribed.html",
        context_builder="guild_mailing_list_unsubscribed_context",
    ),
    GalleryEmail(
        key="council_meeting_reminder",
        name="Council Meeting reminder",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per Email reminder on the Council Reminders page before each Council Meeting, to every "
            "active guild lead and staffer, who can turn it off (#1737). The Where line shows only when the "
            "calendar names a place."
        ),
        edit_pointer=_tpl("membership/emails", "council_meeting_reminder"),
        audience="Every active guild lead and staffer.",
        event_keys=frozenset({"council.meeting_reminder"}),
        text_template="membership/emails/council_meeting_reminder.txt",
        html_template="membership/emails/council_meeting_reminder.html",
        context_builder="council_meeting_reminder_context",
    ),
    GalleryEmail(
        key="orientation_time_proposed",
        name="Orientation new time proposed",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a leader moves a booking with Ask the member first (#853). Carries Accept "
            "new time and Keep my current time links that work without signing in. Goes to the "
            "booked member."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_time_proposed"),
        audience="The member asked to accept a new orientation time.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_time_proposed.txt",
        html_template="membership/emails/orientation_time_proposed.html",
        context_builder="orientation_time_proposed_context",
    ),
    GalleryEmail(
        key="orientation_change_not_made",
        name="Orientation change of time not made",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member asked to move their confirmed orientation to another time (#1738) and it "
            "did not happen: an Orientor declined, the time filled up, or nobody confirmed before it came. "
            "Goes to the booked member; their booking keeps its time."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_change_not_made"),
        audience="The member whose change of time did not go through.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_change_not_made.txt",
        html_template="membership/emails/orientation_change_not_made.html",
        context_builder="orientation_change_not_made_context",
    ),
    GalleryEmail(
        key="orientation_staff_note",
        name="Orientation message (no portal account)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an Orientor writes on the booking of a guest or former member (#1893), who cannot "
            "sign in to read it. Carries the message and the cancel link that works without signing in."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_staff_note"),
        audience="A booked guest or former member.",
        event_keys=frozenset({"orientation.message_to_member"}),
        text_template="membership/emails/orientation_staff_note.txt",
        html_template="membership/emails/orientation_staff_note.html",
        context_builder="orientation_staff_note_context",
    ),
    GalleryEmail(
        key="orientation_thankyou",
        name="Orientation thank-you",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an orientation is marked complete. ON by default: every guild sends it "
            "unless they turn it off. This card shows the standard copy; a guild may write its own "
            "subject and body to override it. Goes to the member who completed the orientation."
        ),
        edit_pointer=(
            "Guild-authored (guild page → Orientations settings); "
            "shell in templates/membership/emails/orientation_thankyou.{txt,html}"
        ),
        audience="The member who completed the orientation.",
        event_keys=frozenset({"orientation_update"}),
        text_template="membership/emails/orientation_thankyou.txt",
        html_template="membership/emails/orientation_thankyou.html",
        context_builder="orientation_thankyou_context",
    ),
    GalleryEmail(
        key="orientation_lead_request",
        name="New orientation request (orientors)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member requests an orientation. Goes to the guild's lead and staff (a personal "
            "slot: the orientor booked plus the lead; equipment: its managers), with one-click confirm / "
            "decline links. Each person's Email switch for Orientation requested decides."
        ),
        edit_pointer=_tpl("membership/emails", "orientation_lead_request"),
        audience="The guild's lead and all of its staff, or the orientor booked plus the lead.",
        event_keys=frozenset({"orientation_requested"}),
        text_template="membership/emails/orientation_lead_request.txt",
        html_template="membership/emails/orientation_lead_request.html",
        context_builder="orientation_lead_request_context",
    ),
    GalleryEmail(
        key="orientation_orphan_payment_alert",
        name="Orphaned orientation payment alert (admin)",
        section="Guilds & Orientations",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a paid orientation Checkout lands with no live booking to credit (the hold "
            "was released while Stripe reported it unpaid, or resolved without recording a payment) "
            "— the refund must happen from the Stripe dashboard. Goes to the Billing Administrators."
        ),
        edit_pointer="Text authored in code (membership/webhook_handlers.py::_send_orphan_payment_alert)",
        audience="Holders of the Billing Administrator capability (always emailed).",
        event_keys=frozenset({"membership.orientation_orphan_payment"}),
        context_builder="orientation_orphan_payment_alert_context",
    ),
    GalleryEmail(
        key="discord_guilds_imported",
        name="Your Past Lives guilds are set up (Discord link)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once, right after a member links their Discord account and their guilds are "
            "imported. Goes to the member who linked."
        ),
        edit_pointer=_tpl("membership/emails", "discord_guilds_imported"),
        audience="The member who just linked Discord.",
        event_keys=frozenset({"discord_guilds_imported"}),
        text_template="membership/emails/discord_guilds_imported.txt",
        html_template="membership/emails/discord_guilds_imported.html",
        context_builder="discord_guilds_imported_context",
    ),
    GalleryEmail(
        key="guild_welcome",
        name="Guild welcome (member joined)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member deliberately joins a guild (the Join This Guild button with the "
            "welcome box checked, or the Discord /join-guild command). ON by default: every guild "
            "sends it unless they turn it off. This card shows the standard copy; a guild may write "
            "its own subject and body to override it. Goes to the member who just joined."
        ),
        edit_pointer=(
            "Guild-authored (guild editor → Welcome Email tab); "
            "shell in templates/membership/emails/guild_welcome.{txt,html}"
        ),
        audience="The member who just joined the guild.",
        event_keys=frozenset({"guild_welcome"}),
        text_template="membership/emails/guild_welcome.txt",
        html_template="membership/emails/guild_welcome.html",
        context_builder="guild_welcome_context",
    ),
    GalleryEmail(
        key="wiki_guild_digest",
        name="Guild wiki digest (monthly)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent on the 1st of the month to each guild's leadership, summarising their wiki: pages "
            "added last month, pages past their review date, and what members searched for and didn't "
            "find. A guild with nothing to report gets no email at all."
        ),
        edit_pointer=_tpl("membership/emails", "wiki_guild_digest"),
        audience="The guild's lead and every staff role, orientors included.",
        event_keys=frozenset({"wiki.guild_digest_monthly"}),
        text_template="membership/emails/wiki_guild_digest.txt",
        html_template="membership/emails/wiki_guild_digest.html",
        context_builder="wiki_guild_digest_context",
    ),
    GalleryEmail(
        key="kiln_use_report",
        name="Kiln Use Overview (monthly)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent on the 1st of the month to the Ceramics Guild's lead and staff: last month's bisque and "
            "glaze runs, pieces fired, and kiln space in cubic inches per maker, clay and glaze. A month "
            "with no firings gets no email at all."
        ),
        edit_pointer=_tpl("kiln/emails", "kiln_use_report"),
        audience="The kiln crew: the Ceramics Guild's lead and staff.",
        event_keys=frozenset({"kiln.use_report_monthly"}),
        text_template="kiln/emails/kiln_use_report.txt",
        html_template="kiln/emails/kiln_use_report.html",
        context_builder="kiln_use_report_context",
    ),
    GalleryEmail(
        key="piece_sold",
        name="Your piece sold",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per sale to each artist of a piece a Shopper bought from its QR code (#1484). It gives "
            "the price, the artist's exact share and the day it is paid, the share split with the fixed card fee "
            "(#1586). A released card hold is no sale and sends nothing."
        ),
        edit_pointer=_tpl("sell/emails", "piece_sold"),
        audience="Each artist of the piece sold.",
        event_keys=frozenset({"sell.piece_sold"}),
        text_template="sell/emails/piece_sold.txt",
        html_template="sell/emails/piece_sold.html",
        context_builder="piece_sold_context",
    ),
    GalleryEmail(
        key="piece_receipt",
        name="Your receipt (piece)",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per sale to the Shopper who bought a piece from its QR code (#1584), at the email they gave "
            "Stripe Checkout: the piece, its artists, the date and the price paid. No email given, no receipt."
        ),
        edit_pointer=_tpl("sell/emails", "piece_receipt"),
        audience="The Shopper who bought the piece.",
        event_keys=frozenset({"sell.piece_receipt"}),
        text_template="sell/emails/piece_receipt.txt",
        html_template="sell/emails/piece_receipt.html",
        context_builder="piece_receipt_context",
    ),
    # --- Facility tours (#948) -----------------------------------------------
    GalleryEmail(
        key="tour_visitor_confirmed",
        name="Tour booked (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a visitor books a facility tour on tours.pastlives.space, with a calendar invite and the Reschedule and Cancel links. Goes to the address they booked with."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_confirmed"),
        audience="The visitor who booked the tour (by address; most have no account).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_confirmed.txt",
        html_template="tours/emails/visitor_confirmed.html",
        context_builder="tour_visitor_confirmed_context",
    ),
    GalleryEmail(
        key="tour_visitor_moved",
        name="Tour moved (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a visitor moves their tour from the Reschedule link, or accepts a new time a Tour Guide or admin asked for (#1283). The calendar invite keeps its UID with a higher SEQUENCE, so it replaces the old one."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_moved"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_moved.txt",
        html_template="tours/emails/visitor_moved.html",
        context_builder="tour_visitor_moved_context",
    ),
    GalleryEmail(
        key="tour_visitor_cancelled",
        name="Tour cancelled (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a visitor cancels their tour from the Cancel link, or a Tour Guide or admin cancels it from the Tours page (with their optional note), with a calendar cancellation."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_cancelled"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_cancelled.txt",
        html_template="tours/emails/visitor_cancelled.html",
        context_builder="tour_visitor_cancelled_context",
    ),
    GalleryEmail(
        key="tour_visitor_reminder",
        name="Tour reminder (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent on the morning run of a booked tour's own day by the send_daily_reminders job, or now by its guide or an admin from Send Reminder in the Tours Upcoming menu (#1722); never for a cancelled tour."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_reminder"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_reminder.txt",
        html_template="tours/emails/visitor_reminder.html",
        context_builder="tour_visitor_reminder_context",
    ),
    GalleryEmail(
        key="tour_visitor_follow_up",
        name="Tour Follow Up (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent after a tour from the Past tab's Send Follow Up (#1345), or by the send_tour_follow_ups job the hours after the tour Tour Settings set. Morlock's words, signed by the tour's guide; the guest and the Also send to address are both on the To line."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_follow_up"),
        audience="The visitor who took the tour, and Tour Settings' Also send to address (by address).",
        event_keys=frozenset({"tour.follow_up"}),
        text_template="tours/emails/visitor_follow_up.txt",
        html_template="tours/emails/visitor_follow_up.html",
        context_builder="tour_visitor_follow_up_context",
    ),
    GalleryEmail(
        key="tour_guide_booked",
        name="New tour booked (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to the tour's guide when a visitor books one of their tours (with a bell and push), or to the admins when the tour has no guide."
        ),
        edit_pointer=_tpl("tours/emails", "guide_booked"),
        audience="The tour's guide.",
        event_keys=frozenset({"tour.booked"}),
        text_template="tours/emails/guide_booked.txt",
        html_template="tours/emails/guide_booked.html",
        context_builder="tour_guide_booked_context",
    ),
    GalleryEmail(
        key="tour_visitor_declined",
        name="Tour guide had to cancel (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a Confirm First guide declines a booking on the Upcoming tab and no Confirm Automatically guide is free to take it (#1510), with their optional note and a calendar cancel. Its seats are free again. Names no guide."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_declined"),
        audience="The visitor who asked for the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_declined.txt",
        html_template="tours/emails/visitor_declined.html",
        context_builder="tour_visitor_declined_context",
    ),
    GalleryEmail(
        key="tour_visitor_lapsed",
        name="Tour cancelled, time not available (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent by the hand off task queued for a Confirm First booking's confirm by time (the earlier of 48 hours after it was made and 24 hours before the tour, #1409) when the guide never answered and no other guide was free then: it is cancelled, its seats freed, with a calendar cancel. Never calls it a request (#1510)."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_lapsed"),
        audience="The visitor who asked for the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_lapsed.txt",
        html_template="tours/emails/visitor_lapsed.html",
        context_builder="tour_visitor_lapsed_context",
    ),
    GalleryEmail(
        key="tour_visitor_missed_you",
        name="Sorry we missed you! (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once to a visitor marked No show on the Past tab (#1596), by a task queued for the tour's end plus 24 hours, or at once when marked later than that. Nothing goes if the tour is switched back to Attended first, or the visitor gave no email. With Book Another Time."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_missed_you"),
        audience="The visitor who missed the tour (by address).",
        event_keys=frozenset({"tour.missed_you"}),
        text_template="tours/emails/visitor_missed_you.txt",
        html_template="tours/emails/visitor_missed_you.html",
        context_builder="tour_visitor_missed_you_context",
    ),
    GalleryEmail(
        key="tour_visitor_note",
        name="A message about your tour (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a Tour Guide or an admin adds a note to a booking on the Tours page with Also email this to the visitor on (#1274). The note stays on the booking's Notes thread."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_note"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_note.txt",
        html_template="tours/emails/visitor_note.html",
        context_builder="tour_visitor_note_context",
    ),
    GalleryEmail(
        key="tour_guide_lapsed",
        name="Tour request lapsed (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to the guide (with a bell) when a request of theirs reached its confirm by time unanswered and no other guide was free then, so it was cancelled (#1166, #1409)."
        ),
        edit_pointer=_tpl("tours/emails", "guide_changed"),
        audience="The tour's guide.",
        event_keys=frozenset({"tour.visitor_changed"}),
        text_template="tours/emails/guide_changed.txt",
        html_template="tours/emails/guide_changed.html",
        context_builder="tour_guide_lapsed_context",
    ),
    GalleryEmail(
        key="tour_guide_handed_off",
        name="Tour request handed off (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to the guide (with a bell) when a request of theirs reached its confirm by time unanswered and went to another guide free then (#1409). The visitor gets the new guide email with the updated invite, and the new guide New tour booked. A Decline's hand off (#1510) sends this guide nothing."
        ),
        edit_pointer=_tpl("tours/emails", "guide_changed"),
        audience="The guide who let the request lapse.",
        event_keys=frozenset({"tour.visitor_changed"}),
        text_template="tours/emails/guide_changed.txt",
        html_template="tours/emails/guide_changed.html",
        context_builder="tour_guide_handed_off_context",
    ),
    GalleryEmail(
        key="tour_guide_request",
        name="New tour request (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to a guide who confirms first (#1166) when a visitor books one of their tours (with a bell and push). Confirm and Decline open the request on the Upcoming tab."
        ),
        edit_pointer=_tpl("tours/emails", "guide_booked"),
        audience="The tour's guide.",
        event_keys=frozenset({"tour.booked"}),
        text_template="tours/emails/guide_booked.txt",
        html_template="tours/emails/guide_booked.html",
        context_builder="tour_guide_request_context",
    ),
    GalleryEmail(
        key="tour_visitor_new_time",
        name="Tour new time asked (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a Tour Guide or admin reschedules a tour from the Tours page (#1283): it asks the visitor to accept the new time or keep theirs, with the staff note. Nothing moves and no calendar invite goes until they accept."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_new_time"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_new_time.txt",
        html_template="tours/emails/visitor_new_time.html",
        context_builder="tour_visitor_new_time_context",
    ),
    GalleryEmail(
        key="tour_guide_answer",
        name="New tour time answered (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent (with a bell) to the tour's guide, the guide it would move to, and whoever asked, when the visitor accepts a new time, keeps theirs, or accepts one that filled up meanwhile (#1283)."
        ),
        edit_pointer=_tpl("tours/emails", "guide_changed"),
        audience="The tour's guide, the proposed guide and the guide or admin who asked.",
        event_keys=frozenset({"tour.visitor_changed"}),
        text_template="tours/emails/guide_changed.txt",
        html_template="tours/emails/guide_changed.html",
        context_builder="tour_guide_answer_context",
    ),
    GalleryEmail(
        key="tour_guide_trade",
        name="Tour trade offered (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent (with a bell and push) to a guide when another guide offers them a tour (#1308), to a tour's guide when another guide asks to take it, and back to whoever asked when it is declined. Open the Tour only opens the row; Accept and Decline are there."
        ),
        edit_pointer=_tpl("tours/emails", "guide_trade"),
        audience="The guide a trade waits on, or the guide whose trade was declined.",
        event_keys=frozenset({"tour.trade"}),
        text_template="tours/emails/guide_trade.txt",
        html_template="tours/emails/guide_trade.html",
        context_builder="tour_guide_trade_context",
    ),
    GalleryEmail(
        key="tour_guide_checked_in",
        name="Your tour is here (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent (with a bell and push) to the tour's guide when the visitor checks in at the front desk kiosk, or to the admins when the tour has no guide (#1362). Once per booking."
        ),
        edit_pointer=_tpl("tours/emails", "guide_checked_in"),
        audience="The tour's guide, or the admins when it has none.",
        event_keys=frozenset({"tour.checked_in"}),
        text_template="tours/emails/guide_checked_in.txt",
        html_template="tours/emails/guide_checked_in.html",
        context_builder="tour_guide_checked_in_context",
    ),
    GalleryEmail(
        key="tour_visitor_new_guide",
        name="Tour has a new guide (visitor)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to the visitor when guides traded their tour and the new guide accepted (#1308), an FYI with no calendar invite; or when a Confirm First booking went to a free guide at its confirm by time (#1409, #1510), with the updated invite. The same time and their Reschedule and Cancel links."
        ),
        edit_pointer=_tpl("tours/emails", "visitor_new_guide"),
        audience="The visitor who booked the tour (by address).",
        event_keys=frozenset({"tour.visitor_update"}),
        text_template="tours/emails/visitor_new_guide.txt",
        html_template="tours/emails/visitor_new_guide.html",
        context_builder="tour_visitor_new_guide_context",
    ),
    GalleryEmail(
        key="tour_guide_changed",
        name="Tour moved or cancelled (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent to the tour's guide when a visitor moves or cancels it from their email links (with a bell), or when someone else cancels it from the Tours page."
        ),
        edit_pointer=_tpl("tours/emails", "guide_changed"),
        audience="The tour's guide.",
        event_keys=frozenset({"tour.visitor_changed"}),
        text_template="tours/emails/guide_changed.txt",
        html_template="tours/emails/guide_changed.html",
        context_builder="tour_guide_changed_context",
    ),
    GalleryEmail(
        key="tour_guide_calendar_broken",
        name="Reconnect your Google Calendar (guide)",
        section="Guilds & Orientations",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once, with a bell, when Google stops accepting the calendar a Tour Guide connected on My Hours (revoked or expired). Their hours are offered as if no calendar were connected until they reconnect."
        ),
        edit_pointer=_tpl("tours/emails", "guide_calendar_broken"),
        audience="The Tour Guide whose calendar it is.",
        event_keys=frozenset({"tour.calendar_broken"}),
        text_template="tours/emails/guide_calendar_broken.txt",
        html_template="tours/emails/guide_calendar_broken.html",
        context_builder="tour_guide_calendar_broken_context",
    ),
    # --- Billing ---------------------------------------------------------------
    GalleryEmail(
        key="receipt",
        name="Tab receipt",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent after a member's tab is successfully charged — an itemized receipt. Goes to the charged member."
        ),
        edit_pointer=_tpl("billing/email", "receipt"),
        audience="The member whose tab was charged.",
        event_keys=frozenset({"tab_charged"}),
        text_template="billing/email/receipt.txt",
        html_template="billing/email/receipt.html",
        context_builder="receipt_context",
    ),
    GalleryEmail(
        key="gift_certificate",
        name="Gift certificate (to the recipient)",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once when a gift certificate's payment lands (#1490): the amount, the buyer's message, "
            "the code and how to redeem it on My Tab."
        ),
        edit_pointer=_tpl("billing/email", "gift_certificate"),
        audience="Whoever the buyer named; they may have no account.",
        event_keys=frozenset({"billing.gift_certificate"}),
        text_template="billing/email/gift_certificate.txt",
        html_template="billing/email/gift_certificate.html",
        context_builder="gift_certificate_context",
    ),
    GalleryEmail(
        key="gift_certificate_receipt",
        name="Gift certificate receipt (to the buyer)",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent once with the recipient's email: what was paid, who it is for and the code.",
        edit_pointer=_tpl("billing/email", "gift_certificate_receipt"),
        audience="The buyer, signed in or not.",
        event_keys=frozenset({"billing.gift_certificate_receipt"}),
        text_template="billing/email/gift_certificate_receipt.txt",
        html_template="billing/email/gift_certificate_receipt.html",
        context_builder="gift_certificate_receipt_context",
    ),
    GalleryEmail(
        key="monthly_money_report",
        name="Monthly money report (to admins)",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent once per month when the month end job takes the just ended month's Reconciliation snapshot, "
            "or finds it taken by hand (#1830): the headline numbers, gift credit sold and spent, a button to the "
            "snapshot, and the report attached as a PDF and a CSV."
        ),
        edit_pointer=_tpl("billing/email", "monthly_money_report"),
        audience="Every admin (Active, Admin role), one email each.",
        event_keys=frozenset({"billing.money_report"}),
        text_template="billing/email/monthly_money_report.txt",
        html_template="billing/email/monthly_money_report.html",
        context_builder="monthly_money_report_context",
    ),
    GalleryEmail(
        key="charge_failed_admin",
        name="Tab charge failed (admin notice)",
        section="Billing",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when a member's tab charge fails. Goes to all FOG admins (the member gets an "
            "in-app notification only — their email for this event is opt-in)."
        ),
        edit_pointer=_tpl("billing/email", "charge_failed_admin"),
        audience="All FOG admins.",
        event_keys=frozenset({"tab_charge_failed"}),
        text_template="billing/email/charge_failed_admin.txt",
        html_template="billing/email/charge_failed_admin.html",
        context_builder="charge_failed_admin_context",
    ),
    # --- Announcements & Release (special renderers) ---------------------------
    GalleryEmail(
        key="monthly_update",
        name="Monthly Member Portal update",
        section="Announcements & Release",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent when an admin presses Send on the Monthly Update page (Email Members). Each "
            "activated member gets only the lines for their roles: member lines for everyone, "
            "plus instructor and guild staff lines for those who hold them. A member whose roles "
            "match no kept line gets nothing. Shown here as an instructor gets it."
        ),
        edit_pointer=_tpl("membership/emails", "monthly_update"),
        audience="Every activated member whose roles match a kept line.",
        event_keys=frozenset({"member_portal.monthly_update"}),
        text_template="membership/emails/monthly_update.txt",
        html_template="membership/emails/monthly_update.html",
        context_builder="monthly_update_context",
    ),
    GalleryEmail(
        key="monthly_update_ready",
        name="Monthly Update ready to send",
        section="Announcements & Release",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note="Sent on the 1st of the month to every admin, with a bell notice: last month's Monthly Update is drafted.",
        edit_pointer=_tpl("membership/emails", "monthly_update_ready"),
        audience="All FOG admins.",
        event_keys=frozenset({"member_portal.monthly_update_ready"}),
        text_template="membership/emails/monthly_update_ready.txt",
        html_template="membership/emails/monthly_update_ready.html",
        context_builder="monthly_update_ready_context",
    ),
    GalleryEmail(
        key="release_update",
        name="Release update (What's new)",
        section="Announcements & Release",
        renderer=Renderer.RELEASE,
        trigger_note=(
            "Sent only by the send_release_email_test command, to the address it names. The "
            "Email Members page sends the Monthly Update in its place (#1778)."
        ),
        edit_pointer=("Renderer core/release_email.py + templates/membership/emails/_release_shell.html"),
        audience="Every activated member (has signed in at least once).",
        event_keys=frozenset({"site_announcement"}),
        context_builder="release_context",
    ),
    GalleryEmail(
        key="announcement",
        name="Site / guild announcement (composer)",
        section="Announcements & Release",
        renderer=Renderer.ANNOUNCEMENT,
        trigger_note=(
            "Sent when staff compose an announcement in the wizard and choose to also email it. "
            "Goes to every activated member (site-wide) or the guild's joined members (guild)."
        ),
        edit_pointer=(
            "Composed in the announcement wizard; shell in membership/models.py::build_announcement_email_html"
        ),
        audience="Every activated member, or one guild's joined members.",
        event_keys=frozenset({"site_announcement"}),
        context_builder="announcement_context",
    ),
    # --- System/Auth -----------------------------------------------------------
    GalleryEmail(
        key="login_code",
        name="Login code",
        section="System/Auth",
        renderer=Renderer.ALLAUTH,
        trigger_note=(
            "Sent whenever someone requests a sign-in code on the login page. Goes to the address they entered."
        ),
        edit_pointer="Template in code (templates/account/email/login_code_*.{txt,html})",
        audience="The person signing in.",
        template_prefix="login_code",
        context_builder="login_code_context",
    ),
    GalleryEmail(
        key="password_changed",
        name="Password set, changed or removed",
        section="System/Auth",
        renderer=Renderer.SHELL_TEMPLATE,
        trigger_note=(
            "Sent each time a member's password is set, changed or removed, by them in Settings or by an "
            "admin (#1844). A security notice nobody can turn off. A shared iPad's account gets none."
        ),
        edit_pointer=_tpl("membership/emails", "password_changed"),
        audience="Every verified address on the member's account.",
        text_template="membership/emails/password_changed.txt",
        html_template="membership/emails/password_changed.html",
        context_builder="password_changed_context",
    ),
    GalleryEmail(
        key="unknown_account",
        name="No account found",
        section="System/Auth",
        renderer=Renderer.ALLAUTH,
        trigger_note=(
            "Sent when someone requests a login code for an email address we have no account for. "
            "Goes to the address they entered."
        ),
        edit_pointer="Template in code (templates/account/email/unknown_account_*.{txt,html})",
        audience="The address with no account on file.",
        template_prefix="unknown_account",
        context_builder="unknown_account_context",
    ),
    GalleryEmail(
        key="account_already_exists",
        name="Account already exists",
        section="System/Auth",
        renderer=Renderer.ALLAUTH,
        trigger_note=(
            "Sent when someone tries to sign up with an email address that already has an account. "
            "Goes to that address."
        ),
        edit_pointer="Template in code (templates/account/email/account_already_exists_*.{txt,html})",
        audience="The existing account's address.",
        template_prefix="account_already_exists",
        context_builder="account_already_exists_context",
    ),
    GalleryEmail(
        key="late_fee_orphan_payment_alert",
        name="Orphaned late cancellation fee payment alert (admin)",
        section="Billing",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a paid late cancellation fee Checkout lands with no fee to mark paid (the fee "
            "row is gone, or was waived or refunded before the money landed) — the refund must "
            "happen from the Stripe dashboard. Goes to the Billing Administrators."
        ),
        edit_pointer="Text authored in code (billing/webhook_handlers.py::_send_orphan_fee_alert)",
        audience="Holders of the Billing Administrator capability (always emailed).",
        event_keys=frozenset({"billing.late_fee_orphan_payment"}),
        context_builder="late_fee_orphan_payment_alert_context",
    ),
    GalleryEmail(
        key="gift_certificate_reversed_alert",
        name="Gift certificate payment reversed alert (admin)",
        section="Billing",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a gift certificate's payment is disputed or refunded in Stripe. The app freezes what "
            "the code and its redeemer's credit from it still hold; the email says what was frozen and what "
            "was already spent. Goes to the Billing Administrators."
        ),
        edit_pointer="Text authored in code (billing/gift_certificates.py::reversed_alert_text)",
        audience="Holders of the Billing Administrator capability (always emailed).",
        event_keys=frozenset({"billing.gift_certificate_reversed"}),
        context_builder="gift_certificate_reversed_alert_context",
    ),
    GalleryEmail(
        key="gift_code_short_alert",
        name="Gift code short on a piece sale alert (admin)",
        section="Billing",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when a piece sale's card was already charged but its gift code held less than it was to pay. "
            "The sale stands and Past Lives absorbs the difference. Goes to the Billing Administrators."
        ),
        edit_pointer="Text authored in code (sell/notices.py::code_short_text)",
        audience="Holders of the Billing Administrator capability (always emailed).",
        event_keys=frozenset({"sell.gift_code_short"}),
        context_builder="gift_code_short_alert_context",
    ),
    GalleryEmail(
        key="find_account",
        name="Find my account (login link)",
        section="System/Auth",
        renderer=Renderer.INLINE_STRING,
        trigger_note=(
            "Sent when someone uses Find Your Account and their name matches an active member. "
            "Plain-text only — reminds them of their account email and links the login page. "
            "Goes to the member's email on file."
        ),
        edit_pointer="Text authored in code (core/forms.py::FindAccountForm.send_login_email)",
        audience="The matched member's email on file.",
        context_builder="find_account_context",
    ),
]

# Every spine event key whose EMAIL ships as a structural template above. The family-1
# derivation tests membership here FIRST — before the EMAIL-off classification — so a
# member-OFF event that still emails staff through a shell template (tab_charge_failed →
# charge_failed_admin) renders as its structural card instead of landing in "No email".
_STRUCTURAL_EVENT_KEYS: frozenset[str] = frozenset().union(*(e.event_keys for e in STRUCTURAL_EMAILS))

# Hand-written trigger notes for spine events whose registry description reads thin
# as a "Sent when…" sentence. Everything else derives from the event description.
_TRIGGER_NOTES: dict[str, str] = {
    "guild_announcement": (
        "Sent when a guild lead or staffer posts an announcement to their guild (members can opt out)."
    ),
    "member.invited": "Sent when an admin invites a prospective member to Past Lives.",
    "member.login_invite": (
        "Sent when an admin emails an existing member who has never signed in a first-time sign-in link."
    ),
    "voting.closing_soon": (
        "Sent a few days before the monthly guild-funding vote closes, to each member who has "
        "already voted, with their recorded picks."
    ),
    "voting.vote_soon": "Sent as a nudge to members who have signed in but haven't cast a funding vote yet.",
    "voting.officers_closing_soon": (
        "Sent a few days before the monthly guild-funding vote closes, to guild leadership, "
        "with live turnout so they can rally their guilds."
    ),
    "voting.results_published": (
        "The headless fallback: sent only when send_funding_results is run by hand for a funding "
        "snapshot, each voter getting their personalized results. Results normally go out as an "
        "announcement the admin drafts from the Voting page and sends through the composer."
    ),
    "voting.results_ready": (
        "Sent to admins when a funding snapshot is taken and the results are ready to review and send."
    ),
    "release.published": "Sent when a new release of the Past Lives app is announced.",
}


# Events whose EMAIL audience is NOT the one their in-app recipient resolver describes,
# because the send addresses explicit ``email_to`` addresses instead (the guest-safe
# transactional path). The card must document who gets the *email*, so these win over
# ``audience_description``.
_EMAIL_AUDIENCE_OVERRIDES: dict[str, str] = {
    "class_cancelled": (
        "Everyone holding a spot on the class — members and guests alike. "
        "(The in-app bell row still goes to every active member.)"
    ),
    "refund_issued": "Whoever booked the registration, member or guest, at the address they booked with.",
}


def _spine_audience(event: EventType) -> str:
    """Who receives this event's EMAIL — the override when one exists, else the resolver."""
    return _EMAIL_AUDIENCE_OVERRIDES.get(event.key, audience_description(event))


def _spine_trigger_note(event: EventType) -> str:
    """The plain-language trigger note for a derived spine card."""
    if event.key in _TRIGGER_NOTES:
        return f"{_TRIGGER_NOTES[event.key]} Goes to: {_spine_audience(event)}"
    desc = event.description.rstrip(".")
    desc = desc[0].lower() + desc[1:] if desc else event.label.lower()
    return f"Sent when {desc}. Goes to: {_spine_audience(event)}"


# Appended to an opt-in card's trigger note so reviewers know the email is off by default.
_OPT_IN_NOTE = (
    " Email is OFF by default for this event, so only members who opt in receive it — "
    "this card shows the generic notification copy they get."
)


def _spine_entry(event: EventType, *, section: str | None = None, opt_in: bool = False) -> GalleryEmail:
    """Build the derived SPINE_COPY gallery entry for one emailing spine event.

    ``section`` overrides the category-derived group (the opt-in events all land in
    :data:`OPT_IN_SECTION`); ``opt_in`` appends the off-by-default qualifier to the note.
    """
    resolved_section = section or _CATEGORY_SECTIONS[event.category]
    trigger_note = _spine_trigger_note(event)
    if opt_in:
        trigger_note += _OPT_IN_NOTE
    return GalleryEmail(
        key=event.key,
        name=event.label,
        section=resolved_section,
        renderer=Renderer.SPINE_COPY,
        trigger_note=trigger_note,
        edit_pointer="Edit in Site Settings → Notifications",
        audience=_spine_audience(event),
        event_keys=frozenset({event.key}),
    )


def _no_email_reason(event: EventType) -> str:
    """Why an event sends no email at all — shown in the closing note-section.

    Only reached for events with NO email channel (Discord / in-app only); opt-in
    events (an EMAIL channel defaulted OFF) are carded under :data:`OPT_IN_SECTION`.
    """
    channels = " + ".join(c.value.replace("_", " ") for c in event.channel_list)
    return f"{channels} only — no email channel"


def gallery_emails() -> list[GalleryEmail]:
    """Every gallery card: structural/special entries + the derived spine cards.

    Family-1 derivation order (M2): the structural dedup check runs BEFORE the
    EMAIL-off classification, so a member-OFF event whose email ships via a shell
    template renders as its structural card. An event whose EMAIL channel is defaulted
    OFF (opt-in) still SENDS an email — the generic notification copy — so it is carded
    under :data:`OPT_IN_SECTION` at the top of the page rather than dropped into the
    "No email is sent" note. Only events with no EMAIL channel at all are omitted here.
    """
    derived: list[GalleryEmail] = []
    for event in all_events():
        if event.key in _STRUCTURAL_EVENT_KEYS:
            continue  # its email ships as a structural template — rendered by that entry
        email = event.channel(Channel.EMAIL)
        if email is None:
            continue  # no email channel at all — listed in the "No email is sent" section
        if email.default is ChannelDefault.OFF:
            derived.append(_spine_entry(event, section=OPT_IN_SECTION, opt_in=True))
        else:
            derived.append(_spine_entry(event))
    return list(STRUCTURAL_EMAILS) + derived


def no_email_events() -> list[tuple[EventType, str]]:
    """Every spine event that sends NO email at all, with the plain-language reason.

    Only events with no EMAIL channel (Discord / in-app only) land here. Opt-in events
    (an EMAIL channel defaulted OFF) do send an email and are carded under
    :data:`OPT_IN_SECTION` instead — they used to be mislabeled here as sending no email.
    """
    out: list[tuple[EventType, str]] = []
    for event in all_events():
        if event.key in _STRUCTURAL_EVENT_KEYS:
            continue
        email = event.channel(Channel.EMAIL)
        if email is None:
            out.append((event, _no_email_reason(event)))
    return out


# --- Guard 1 — template-pair discovery ----------------------------------------

# The email template dirs the app renders standalone emails from.
_TEMPLATE_DIRS: tuple[str, ...] = (
    "templates/core/emails",
    "templates/classes/emails",
    "templates/membership/emails",
    "templates/billing/email",
    "templates/account/email",
    "templates/tours/emails",
    "templates/kiln/emails",
    "templates/sell/emails",
)

_ALLAUTH_MESSAGE_SUFFIX = "_message"


def discover_template_pairs() -> set[str]:
    """Every standalone email template pair under the email dirs.

    A pair is an ``.html`` not starting with ``_`` that has a sibling ``.txt`` of the
    same basename. allauth's ``<prefix>_message.{html,txt}`` counts as one pair keyed
    ``<prefix>``. The underscore rule + sibling rule naturally exclude every include
    and shell (``_base.html``, ``_footer.*``, ``notification_shell.html``,
    ``base_message.txt``, …).
    """
    pairs: set[str] = set()
    for rel in _TEMPLATE_DIRS:
        directory = REPO_ROOT / rel
        for html in directory.glob("*.html"):
            if html.name.startswith("_"):
                continue
            base = html.stem
            if not (directory / f"{base}.txt").exists():
                continue
            if base.endswith(_ALLAUTH_MESSAGE_SUFFIX):
                pairs.add(base[: -len(_ALLAUTH_MESSAGE_SUFFIX)])
            else:
                pairs.add(base)
    return pairs


def registered_template_pairs() -> set[str]:
    """The template-pair keys the registry covers (specials have no discoverable pair)."""
    keys: set[str] = set()
    for entry in STRUCTURAL_EMAILS:
        if entry.renderer is Renderer.SHELL_TEMPLATE and entry.html_template:
            keys.add(Path(entry.html_template).stem)
        elif entry.renderer is Renderer.WELCOME:
            keys.add(entry.key)  # renders its pair via _welcome_email_bodies, no template fields
        elif entry.renderer is Renderer.ALLAUTH and entry.template_prefix:
            keys.add(entry.template_prefix)
    return keys


class EmailGalleryIncomplete(Exception):
    """Raised when a discovered email template pair has no gallery registration."""


def assert_registry_complete() -> None:
    """Fail loudly when a discovered template pair is not registered (Guard 1)."""
    missing = discover_template_pairs() - registered_template_pairs()
    if missing:
        raise EmailGalleryIncomplete(
            f"Email template pairs with no gallery registration: {sorted(missing)} — "
            "register them in tests/e2e/email_gallery/registry.py so their copy is reviewable."
        )


# --- Guard 2 — inline-string send discovery (B3) ------------------------------

# App packages scanned for direct ``core.email.send`` call sites. The spine's own
# transport (core/events/emit.py + core/events/channels.py) is the choke-point every
# family-1/2 email already funnels through, so those two modules are exempt.
_APP_DIRS: tuple[str, ...] = ("classes", "membership", "billing", "core", "hub", "plfog")
_SPINE_TRANSPORT_MODULES: frozenset[str] = frozenset({"core/events/emit.py", "core/events/channels.py"})
_SKIP_DIR_NAMES: frozenset[str] = frozenset({"tests", "spec", "migrations"})

# trigger_kinds whose copy IS rendered by a gallery card.
_REGISTERED_INLINE_KINDS: dict[str, str] = {
    "core.find_account": "the find_account INLINE_STRING card",
    "classes.welcome_email": "the welcome WELCOME card (this is the real send)",
    "classes.registration_resume_link": "the registration_resume_link INLINE_STRING card",
    "classes.eventbrite_rules_failed": "the eventbrite_rules_failed INLINE_STRING card",
    "wiki.page_archived": "the wiki_page_archived card",
    "wiki.proposal_declined": "the wiki_proposal_declined card",
    "auth.password_changed": "the password_changed card",
    "billing.money_report": "the monthly_money_report card (this is the real send, #1830)",
}

# trigger_kinds deliberately NOT carded, each with the reason.
_INLINE_EMAIL_ALLOWLIST: dict[str, str] = {
    "classes.welcome_email_test": "identical body to the welcome card with a [Test] subject prefix",
    "release_email.test": "test-send of the release email to one admin — same copy as the release_update card",
    "monthly_update.test": "Send test on the Monthly Update page, to the admin alone; same copy as the monthly_update card",
    "announcement.test": "test-send of the announcement composer — same copy as the announcement card",
    "hub.beta_feedback": "member-authored free-text feedback forwarded to staff — no app copy to approve",
}

# Send sites whose trigger_kind is computed (not a string literal), keyed by
# repo-relative module path, each with the reason its copy is still covered.
_DYNAMIC_SEND_ALLOWLIST: dict[str, str] = {
    "plfog/adapters.py": (
        "the allauth adapter derives auth.* trigger kinds from the template prefix — "
        "its copy is the account/email templates, covered by the ALLAUTH cards + Guard 1"
    ),
}


def _iter_app_modules() -> list[Path]:
    modules: list[Path] = []
    for app in _APP_DIRS:
        for path in (REPO_ROOT / app).rglob("*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in _SPINE_TRANSPORT_MODULES:
                continue
            parts = set(path.relative_to(REPO_ROOT).parts)
            if parts & _SKIP_DIR_NAMES or path.name.endswith("_spec.py"):
                continue
            modules.append(path)
    return modules


def _send_aliases(tree: "object") -> tuple[set[str], set[str]]:
    """(direct-call names, module-attribute names) that reach ``core.email.send`` in a module."""
    import ast

    func_names: set[str] = set()
    module_names: set[str] = set()
    assert isinstance(tree, ast.AST)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.module == "core.email":
                for alias in node.names:
                    if alias.name == "send":
                        func_names.add(alias.asname or alias.name)
            elif node.module == "core":
                for alias in node.names:
                    if alias.name == "email":
                        module_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "core.email" and alias.asname:
                    module_names.add(alias.asname)
    return func_names, module_names


def discover_inline_sends() -> tuple[dict[str, list[str]], list[str]]:
    """Every direct ``core.email.send`` call site in the app tree.

    Returns ``(literal_kinds, dynamic_sites)``: a map of each literal ``trigger_kind``
    to the modules calling with it, and the modules whose ``trigger_kind`` argument is
    computed rather than a string literal (those must be in the dynamic allowlist).
    """
    import ast

    literal_kinds: dict[str, list[str]] = {}
    dynamic_sites: list[str] = []
    for path in _iter_app_modules():
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        func_names, module_names = _send_aliases(tree)
        if not func_names and not module_names:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            is_send = (isinstance(func, ast.Name) and func.id in func_names) or (
                isinstance(func, ast.Attribute)
                and func.attr == "send"
                and isinstance(func.value, ast.Name)
                and func.value.id in module_names
            )
            if not is_send:
                continue
            kind = next((kw.value for kw in node.keywords if kw.arg == "trigger_kind"), None)
            if isinstance(kind, ast.Constant) and isinstance(kind.value, str):
                literal_kinds.setdefault(kind.value, []).append(rel)
            else:
                dynamic_sites.append(rel)
    return literal_kinds, dynamic_sites


def unregistered_inline_sends() -> tuple[dict[str, list[str]], list[str]]:
    """Inline sends the gallery neither cards nor allowlists (Guard 2). Empty when complete."""
    literal_kinds, dynamic_sites = discover_inline_sends()
    covered = set(_REGISTERED_INLINE_KINDS) | set(_INLINE_EMAIL_ALLOWLIST)
    missing_kinds = {k: sites for k, sites in literal_kinds.items() if k not in covered}
    missing_dynamic = [site for site in dynamic_sites if site not in _DYNAMIC_SEND_ALLOWLIST]
    return missing_kinds, missing_dynamic
