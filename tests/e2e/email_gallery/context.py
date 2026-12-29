"""Sample-context builders for the email gallery — factory-built, realistic data.

One builder per email (or per small family), each returning exactly what its
renderer needs. Seed values follow ``screenshots_spec._seed`` (Robin Vale,
"Intro to Lost-Wax Casting", Ceramics Guild) so every card reads against
realistic content. Absolute URLs use the app's own ``_absolute_url`` helpers so
links are never bare paths. Everything is created inside the capture spec's
transactional ``db`` fixture, so nothing ever touches a real database.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.contrib.sites.models import Site
from django.urls import reverse
from django.utils import timezone

MEMBER_NAME = "Robin Vale"
MEMBER_EMAIL = "robin.vale@example.com"
SITE_DOMAIN = "members.pastlives.space"


@dataclass
class SampleData:
    """The seeded objects every builder draws from."""

    member: Any  # membership.models.Member — the registrant / orientee / tab owner
    instructor: Any  # membership.models.Member — the class's instructor
    lead: Any  # membership.models.Member — the guild's lead
    guild: Any  # membership.models.Guild
    offering: Any  # classes.models.ClassOffering (published, welcome email authored)
    registration: Any  # classes.models.Registration (confirmed)
    waitlisted: Any  # classes.models.Registration (waitlisted)
    approval_pending: Any  # classes.models.ClassApproval (guild-lead gate, pending)
    approval_decided: Any  # classes.models.ClassApproval (admin gate, approved)
    booking: Any  # membership.models.OrientationBooking
    charge: Any  # billing.models.TabCharge (with entries)


def build_sample_data() -> SampleData:
    """Seed one representative slice of data for every email family."""
    from classes.factories import CategoryFactory, ClassSessionFactory, InstructorFactory, RegistrationFactory
    from classes.models import ClassApproval, ClassOffering, Registration
    from tests.billing.factories import TabChargeFactory, TabEntryFactory, TabFactory
    from tests.membership.factories import (
        GuildFactory,
        GuildOrientationSettingsFactory,
        MemberFactory,
        OrientationBookingFactory,
        OrientationSlotFactory,
    )

    # Realistic host for the find_account login link (built from the current Site).
    site = Site.objects.get_current()
    site.domain = SITE_DOMAIN
    site.name = "Past Lives Makerspace"
    site.save()

    member = MemberFactory(
        full_legal_name=MEMBER_NAME,
        preferred_name="Robin",
        _pre_signup_email=MEMBER_EMAIL,
    )
    lead = MemberFactory(full_legal_name="Mara Quill", _pre_signup_email="mara.quill@example.com")
    guild = GuildFactory(
        name="Ceramics Guild",
        about="Wheel-throwing, glazing, and kiln firings — all skill levels.",
    )
    guild.guild_lead = lead
    guild.save()
    GuildOrientationSettingsFactory(
        guild=guild,
        # Left blank on purpose so the gallery renders the STANDARD thank-you (on by
        # default). A guild that writes its own subject/body overrides it.
        thankyou_email_enabled=True,
        thankyou_email_subject="",
        thankyou_email_body="",
    )

    instructor = InstructorFactory(
        full_legal_name="Robin Vale",
        _pre_signup_email=MEMBER_EMAIL,
        instructor_slug="robin-vale",
        about_me="Longtime metalsmith and studio lead. Teaches casting and fabrication.",
    )
    category = CategoryFactory(name="Ceramics", slug="ceramics")
    offering = _published_offering(category=category, instructor=instructor)
    base = timezone.now() + timedelta(days=10)
    ClassSessionFactory(class_offering=offering, starts_at=base, ends_at=base + timedelta(hours=3))

    registration = RegistrationFactory(
        class_offering=offering,
        first_name="Avery",
        last_name="Lim",
        email="avery.lim@example.com",
        status=Registration.Status.CONFIRMED,
        amount_paid_cents=4500,
        member=member,
    )
    waitlisted = RegistrationFactory(
        class_offering=offering,
        first_name="Dana",
        last_name="Reyes",
        email="dana.reyes@example.com",
        status=Registration.Status.WAITLISTED,
        member=None,
    )

    approval_pending = ClassApproval.objects.create(class_offering=offering, role=ClassApproval.Role.GUILD_LEAD)
    approval_decided = ClassApproval.objects.create(
        class_offering=offering,
        role=ClassApproval.Role.ADMIN,
        decision=ClassApproval.Decision.APPROVED,
        notes="Looks great — clear materials list and sensible safety notes.",
        decided_at=timezone.now(),
    )
    # The decided card renders the "fully approved / your class is live" outcome.
    offering.status = ClassOffering.Status.PUBLISHED
    offering.save(update_fields=["status"])

    slot = OrientationSlotFactory(
        guild=guild,
        starts_at=timezone.now() + timedelta(days=4),
        ends_at=timezone.now() + timedelta(days=4, hours=1),
        location="Ceramics studio — meet by the kilns",
    )
    booking = OrientationBookingFactory(slot=slot, member=member)

    tab = TabFactory(member=member)
    charge = TabChargeFactory(tab=tab, amount=Decimal("47.50"), charged_at=timezone.now())
    TabEntryFactory(tab=tab, tab_charge=charge, description="Community clay — 25 lb bag", amount=Decimal("32.50"))
    TabEntryFactory(tab=tab, tab_charge=charge, description="Kiln firing — cone 6 shelf", amount=Decimal("15.00"))

    return SampleData(
        member=member,
        instructor=instructor,
        lead=lead,
        guild=guild,
        offering=offering,
        registration=registration,
        waitlisted=waitlisted,
        approval_pending=approval_pending,
        approval_decided=approval_decided,
        booking=booking,
        charge=charge,
    )


def _published_offering(**kwargs: Any) -> Any:
    """A published "Intro to Lost-Wax Casting" with an instructor-authored welcome email (M4)."""
    from classes.factories import ClassOfferingFactory
    from classes.models import ClassOffering

    return ClassOfferingFactory(
        title="Intro to Lost-Wax Casting",
        slug="intro-to-lost-wax-casting",
        status=ClassOffering.Status.PUBLISHED,
        is_private=False,
        price_cents=4500,
        capacity=8,
        description=(
            "Carve a model in wax, invest it, burn it out, and pour molten bronze to cast your own "
            "small sculpture. No experience needed — all tools and materials provided."
        ),
        welcome_email_enabled=True,
        welcome_email_subject="Welcome to Lost-Wax Casting — a few things before we start",
        welcome_email_body=(
            "So glad you're joining us! Please wear closed-toe shoes and bring an apron. We provide "
            "all wax, tools, and metal. Doors open 15 minutes early — come find me at the casting "
            "bench. — Robin"
        ),
        **kwargs,
    )


# --- Classes / Teaching --------------------------------------------------------


def _class_urls(data: SampleData, registration: Any) -> dict[str, str]:
    from classes.emails import _absolute_url

    return {
        "self_serve_url": _absolute_url(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ),
        "class_url": data.offering.public_url,
    }


def _upcoming_sessions(data: SampleData) -> list[Any]:
    return list(data.offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))


def _gifted_registration(data: SampleData) -> Any:
    """The sample registration as a gift from Tamsin, unsaved: a fresh copy, so no other card sees the gift."""
    from classes.models import Registration, RegistrationGift

    registration = Registration.objects.get(pk=data.registration.pk)
    registration.gift = RegistrationGift(
        buyer_first_name="Tamsin",
        buyer_last_name="Lee",
        buyer_email="tamsin@example.com",
        message="Saw this and thought of you. Make me a mug?",
    )
    return registration


def class_gift_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_gift_emails``, the recipient's gift email."""
    from classes.emails import gift_email_context

    registration = _gifted_registration(data)
    return {
        "subject": f"Tamsin gave you a class: {data.offering.title}",
        "template_context": gift_email_context(registration),
    }


def class_gifted_seat_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_gifted_seat_email``: a Gift a Class seat the instructor gave, no name yet (#1703)."""
    from classes.emails import gifted_seat_context, gifted_seat_subject
    from classes.models import Registration

    registration = Registration.objects.get(pk=data.registration.pk)
    registration.source = Registration.Source.GIFTED
    registration.gifted_by = data.instructor
    registration.first_name = ""
    registration.last_name = ""
    return {
        "subject": gifted_seat_subject(registration),
        "template_context": gifted_seat_context(registration),
    }


def class_order_receipt_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_order_receipt``, the buyer's one receipt for an order (#1671)."""
    from classes.emails import order_receipt_context

    registration = _gifted_registration(data)
    return {
        "subject": f"Your receipt: {data.offering.title}, 1 seat",
        "template_context": order_receipt_context([registration]),
    }


def confirmation_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_registration_confirmation``."""
    from classes.models import ClassSettings

    registration = data.registration
    urls = _class_urls(data, registration)
    return {
        "subject": f"You're confirmed for {data.offering.title}",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "upcoming_sessions": _upcoming_sessions(data),
            "amount_paid_cents": registration.amount_paid_cents,
            "amount_paid_dollars": f"{registration.amount_paid_cents / 100:.2f}",
            "footer": ClassSettings.load().confirmation_email_footer,
            **urls,
        },
    }


def welcome_context(data: SampleData) -> dict[str, Any]:
    """Inputs for ``classes.emails._welcome_email_bodies`` (the real send's renderer)."""
    urls = _class_urls(data, data.registration)
    return {
        "offering": data.offering,
        "greeting_name": data.registration.first_name,
        "self_serve_url": urls["self_serve_url"],
    }


def instructor_new_registration_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.emit_instructor_new_registration``."""
    from classes.emails import _absolute_url

    registration = data.registration
    offering = data.offering
    return {
        "subject": f"New registration: {registration.first_name} {registration.last_name} for {offering.title}",
        "template_context": {
            "registration": registration,
            "offering": offering,
            "class_url": _class_urls(data, registration)["class_url"],
            "manage_url": _absolute_url(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})),
            "amount_paid": f"{registration.amount_paid_cents / 100:.2f}",
            "spots_filled": offering.seats_taken,
            "minimum_signups": offering.minimum_signups if offering.minimum_signups_at_stake else None,
            "capacity": offering.capacity,
        },
    }


def review_request_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails._emit_review_request`` (guild-lead gate)."""
    from classes.emails import _absolute_url

    row = data.approval_pending
    return {
        "subject": f"Review request: {data.offering.title}",
        "template_context": {
            "offering": data.offering,
            "approval": row,
            "review_url": _absolute_url(reverse("classes:class_review", kwargs={"token": row.token})),
            "role_label": "Guild Lead",
        },
    }


def staff_digest_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``core.events.channels.digest_context``: three classes waiting on one reviewer (#894)."""
    from classes.emails import _absolute_url
    from core.events.channels import digest_context
    from core.models import EventDelivery

    review_url = _absolute_url(reverse("classes:class_review", kwargs={"token": data.approval_pending.token}))
    titles = ["Cutting Board Basics", "Cutting Board: End Grain", "Cutting Board: Juice Groove"]
    rows = [
        EventDelivery(
            event_key="class_review_requested",
            title=f"Review request: {title}",
            body="Alex Eason in the Woodworking Guild requests approval for their upcoming class dates.",
            url=f"{review_url}?sample={index}",
        )
        for index, title in enumerate(titles)
    ]
    rows[-1].body = "Reminded by Alex Eason"
    built = digest_context(rows)
    return {"subject": built["subject"], "template_context": built}


def staff_digest_updates_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``core.events.channels.digest_context`` on a morning of updates only (#894 part 4)."""
    from core.events.channels import digest_context
    from core.models import EventDelivery

    rows = [
        EventDelivery(
            event_key="new_member_joined",
            title="New member joined",
            body="robin.vale just signed up.",
            url="/members/",
            period="signup:1",
        ),
        EventDelivery(
            event_key="equipment.reservation_made",
            title="New reservation on CNC Router",
            body="Robin Vale reserved CNC Router for Saturday, September 12, 2:00 PM to 4:00 PM.",
            url="/equipment/cnc-router/",
            period="reservation:1:made",
        ),
    ]
    built = digest_context(rows)
    return {"subject": built["subject"], "template_context": built}


def review_submitted_instructor_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails._emit_instructor_review_explainer``."""
    from classes.emails import _absolute_url

    return {
        "subject": f"Your class '{data.offering.title}' is in review",
        "template_context": {
            "offering": data.offering,
            "approvals": [data.approval_pending],
            "instructor_url": _absolute_url(reverse("classes:teach_class_edit", kwargs={"pk": data.offering.pk})),
        },
    }


def review_decision_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_class_review_decision`` — the fully-approved outcome."""

    public_url = data.offering.public_url
    return {
        "subject": f"Your class '{data.offering.title}' is live!",
        "template_context": {
            "offering": data.offering,
            "approval": data.approval_decided,
            "edit_url": public_url,
            "public_url": public_url,
            "fully_approved": True,
        },
    }


def waitlist_joined_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_waitlist_joined_confirmation``."""
    registration = data.waitlisted
    return {
        "subject": f"You're on the waitlist for {data.offering.title}",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "position": registration.waitlist_position,
            **_class_urls(data, registration),
        },
    }


def waitlist_spot_opened_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_waitlist_spot_opened``."""
    from classes.emails import _absolute_url
    from classes.models import ClassSettings

    registration = data.waitlisted
    register_url = _absolute_url(data.offering.register_path + f"?waitlist_token={registration.self_serve_token}")
    return {
        "subject": f"A spot opened in {data.offering.title}!",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "register_url": register_url,
            "class_url": _class_urls(data, registration)["class_url"],
            "claim_window_hours": ClassSettings.load().waitlist_claim_window_hours,
        },
    }


def _promoted_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails._promoted_template_context`` for the promoted pair."""
    from classes.emails import _absolute_url

    registration = data.waitlisted
    return {
        "registration": registration,
        "offering": data.offering,
        "upcoming_sessions": _upcoming_sessions(data),
        "pay_url": _absolute_url(
            reverse("classes:my_registration_pay", kwargs={"token": registration.self_serve_token})
        ),
        "amount_due_dollars": "45.00",
        **_class_urls(data, registration),
    }


def promoted_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_waitlist_promoted``."""
    return {
        "subject": f"You're in! {data.offering.title}",
        "template_context": _promoted_context(data),
    }


def promoted_pay_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_payment_link_email``."""
    return {
        "subject": f"You're in! Complete your payment for {data.offering.title}",
        "template_context": _promoted_context(data),
    }


def removed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_removal_notice`` — the paid seat-holder variant."""
    from classes.emails import _absolute_url

    registration = data.registration
    return {
        "subject": f"Your registration for {data.offering.title} was cancelled",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "was_waitlisted": False,
            "show_refund_note": True,
            "amount_paid_dollars": "45.00",
            "class_url": _class_urls(data, registration)["class_url"],
            "browse_url": _absolute_url(reverse("classes:public_list")),
        },
    }


def eventbrite_finish_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_eventbrite_finish_registration`` for a buyer's own ticket."""
    registration = data.registration
    return {
        "subject": f"Finish registering for {data.offering.title}",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "upcoming_sessions": _upcoming_sessions(data),
            "finish_url": _class_urls(data, registration)["self_serve_url"],
            "for_another_seat": False,
            "has_questions": True,
            "offers_account": True,
        },
    }


def moved_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_registration_moved`` — the confirmed seat-holder variant.

    ``source`` is the class they came FROM. The template reads only its title, so a plain
    mapping stands in rather than seeding a second offering just to render one line.
    """
    registration = data.registration
    return {
        "subject": f"You've been moved to {data.offering.title}",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "source": {"title": "Introduction to Wheel Throwing"},
            "upcoming_sessions": _upcoming_sessions(data),
            **_class_urls(data, registration),
            "is_waitlisted": False,
        },
    }


def _date_line(starts: Any) -> str:
    """One two hour date as :attr:`ClassOffering.date_lines` writes it, for the date a class moved from."""
    from django.utils.dateformat import format as date_format

    local = timezone.localtime(starts)
    ends = local + timedelta(hours=2)
    return f"{date_format(local, 'D, M j, Y')} at {date_format(local, 'g:i A')} to {date_format(ends, 'g:i A')}"


def new_dates_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.send_new_dates``: one session moved to a new day and time."""
    registration = data.registration
    return {
        "subject": f"{data.offering.title} has new dates",
        "template_context": {
            "registration": registration,
            "offering": data.offering,
            "before": [_date_line(timezone.now() + timedelta(days=5))],
            "after": data.offering.date_lines,
            **_class_urls(data, registration),
            "is_waitlisted": False,
            "refund_on_cancel": True,
            "refund_to_gifter": False,
            "gift": None,
            "changed_by": data.offering.public_instructor_names or "Past Lives",
            "photo_url": "",
        },
    }


def duplicate_payment_alert_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``classes.emails.send_duplicate_payment_alert`` exactly."""
    from classes.emails import _absolute_url

    registration = data.registration
    offering = data.offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    stripe_url = "https://dashboard.stripe.com/payments/pi_sample_duplicate"
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    return {
        "subject": f"Duplicate payment: {name}, {offering.title}",
        "text_body": (
            f"{name} ({registration.email}) paid $45.00 online for "
            f'"{offering.title}" AFTER the balance was already settled (marked paid by staff, '
            f"or an earlier payment landed first).\n\n"
            f"A refund is owed for one of the two payments.\n\n"
            f"Registration: {detail_url}\n"
            f"Stripe payment: {stripe_url}\n"
            f"Checkout session: cs_sample_duplicate"
        ),
    }


def class_registration_admin_notice_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``classes.emails.send_admin_registration_notification`` exactly."""

    registration = data.registration
    offering = data.offering
    class_url = offering.public_url
    instructor = offering.staff_instructor_names or "N/A"
    minimum_line = f"Needs {offering.minimum_signups} confirmed to run.\n" if offering.minimum_signups_at_stake else ""
    return {
        "subject": f"[Classes] New registration: {registration.first_name} {registration.last_name} — {offering.title}",
        "text_body": (
            f"{registration.first_name} {registration.last_name} ({registration.email}) "
            f'registered for "{offering.title}" (instructor: {instructor}).\n\n'
            f"Status: {registration.get_status_display()}\n"
            f"Paid: ${registration.amount_paid_cents / 100:.2f}\n"
            f"Capacity: {offering.seats_taken}/{offering.capacity}\n"
            f"{minimum_line}\n"
            f"View the class: {class_url}"
        ),
    }


def registration_resume_link_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``classes.emails.send_registration_resume_link`` exactly."""
    from classes.emails import _absolute_url

    registration = data.registration
    offering = data.offering
    self_serve_url = _absolute_url(reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}))
    class_url = offering.public_url
    name = registration.first_name.strip()
    greeting = f"Hi {name}," if name else "Hi,"
    return {
        "subject": f"Your signup for {offering.title}",
        "text_body": (
            f"{greeting}\n\n"
            f'Somebody just started signing up for "{offering.title}" with this email address. '
            f"You already have a signup for that class, so here is the link to it:\n\n"
            f"{self_serve_url}\n\n"
            f"That link opens your registration, where you can finish paying if you still owe "
            f"anything, or cancel it.\n\n"
            f"Class details: {class_url}\n\n"
            f"If this wasn't you, nothing has changed and you can ignore this email. Your "
            f"registration is only reachable through the link above."
        ),
    }


def eventbrite_rules_failed_context(data: SampleData) -> dict[str, Any]:
    """Renders ``classes.emails.eventbrite_rules_failed_email``, the real copy, on a failing sample description."""
    from classes.emails import eventbrite_rules_failed_email
    from core.integrations.eventbrite import check_listing

    offering = data.offering
    check = check_listing(offering.title, "", "<p>Materials are paid at the session (cash/venmo).</p>", [])
    subject, body = eventbrite_rules_failed_email(offering, check.problems)
    return {"subject": subject, "text_body": body}


def orphaned_class_payment_alert_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``classes.emails.send_orphaned_payment_alert`` exactly."""
    from classes.emails import _absolute_url

    registration = data.registration
    offering = data.offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    stripe_url = "https://dashboard.stripe.com/payments/pi_sample_orphaned"
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    return {
        "subject": f"Payment needs a decision: {name}, {offering.title}",
        "text_body": (
            f"{name} ({registration.email}) paid $45.00 online for "
            f'"{offering.title}" through a checkout page that was left open on a registration '
            f"which is now cancelled.\n\n"
            f"That seat already belongs to another live signup for the same person, so this "
            f"payment could not be applied. Either refund it or re-seat them by hand.\n\n"
            f"Registration: {detail_url}\n"
            f"Stripe payment: {stripe_url}\n"
            f"Checkout session: cs_sample_orphaned"
        ),
    }


def class_credit_short_alert_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``classes.emails.send_credit_short_alert`` exactly."""
    from classes.emails import _absolute_url

    registration = data.registration
    offering = data.offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    return {
        "subject": f"Class payment short of its credit: {name}, {offering.title}",
        "text_body": (
            f'{name} ({registration.email}) paid by card for "{offering.title}" with a checkout that planned '
            f"$50.00 of credit or gift code for the rest. That hold had been released before the "
            f"payment landed, and only $20.00 of it was still there.\n\n"
            f"The seat is confirmed with $30.00 still owed. Send a payment link from the roster, "
            f"or refund the payment.\n\n"
            f"Registration: {detail_url}\n"
            f"Stripe payment: https://dashboard.stripe.com/payments/pi_sample_short\n"
            f"Checkout session: cs_sample_short"
        ),
    }


def orientation_orphan_payment_alert_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``membership.webhook_handlers._send_orphan_payment_alert`` exactly."""
    booking = data.booking
    stripe_url = "https://dashboard.stripe.com/payments/pi_sample_orphan"
    return {
        "subject": "Orphaned orientation payment needs a manual refund",
        "text_body": (
            f"A paid orientation Checkout landed with no booking to credit.\n\n"
            f"Booking {booking.pk} no longer exists.\n\n"
            f"The member paid $15.00 and has nothing in the app to show for it. "
            f"Refund the payment from the Stripe dashboard.\n\n"
            f"Stripe payment: {stripe_url}\n"
            f"Checkout session: cs_sample_orphan\n"
            f"Customer email: {data.member.primary_email}"
        ),
    }


def late_fee_orphan_payment_alert_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``billing.webhook_handlers._send_orphan_fee_alert`` exactly."""
    stripe_url = "https://dashboard.stripe.com/payments/pi_sample_late_fee"
    return {
        "subject": "Orphaned late cancellation fee payment needs a manual refund",
        "text_body": (
            "A paid late cancellation fee Checkout landed with no fee to mark paid.\n\n"
            "Late cancellation fee 12 no longer exists.\n\n"
            "The member paid $15.00 and the app has nothing to show for it. "
            "Refund the payment from the Stripe dashboard.\n\n"
            f"Stripe payment: {stripe_url}\n"
            "Checkout session: cs_sample_late_fee\n"
            f"Customer email: {data.member.primary_email}"
        ),
    }


def _sample_certificate() -> Any:
    """An unsaved issued certificate for the gift certificate alerts' cards."""
    from billing.models import GiftCertificate

    return GiftCertificate(
        pk=12,
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        from_name="Tamsin",
        buyer_name="Tamsin Lee",
        buyer_email="tamsin@example.com",
        code="PL-7KQ4-M2XD",
        stripe_payment_id="pi_sample_gift",
    )


def gift_certificate_reversed_alert_context(data: SampleData) -> dict[str, Any]:
    """Renders ``billing.gift_certificates.reversed_alert_text`` itself, for a disputed, partly spent certificate."""
    from billing.gift_certificates import reversed_alert_text
    from billing.models import CertificateFreeze

    result = CertificateFreeze(frozen_cents=2000, frozen_before_cents=0, spent_cents=3000)
    subject, body = reversed_alert_text(_sample_certificate(), reason="dispute", cents=None, result=result)
    return {"subject": subject, "text_body": body}


def gift_code_short_alert_context(data: SampleData) -> dict[str, Any]:
    """Renders ``sell.notices.code_short_text`` itself, for a sale whose code paid $15 of $20."""
    from decimal import Decimal

    from sell.models import Sale
    from sell.notices import code_short_text
    from tests.sell.factories import PieceFactory

    piece = PieceFactory(created_by=data.member, title="Blue Moth Vase", price=Decimal("28.00"))
    sale = Sale(piece=piece, price=Decimal("23.00"), credit_cents=1500, stripe_payment_intent_id="pi_sample_piece")
    subject, body = code_short_text(sale, certificate=_sample_certificate(), planned_cents=2000)
    return {"subject": subject, "text_body": body}


def reminder_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``classes.emails.build_class_reminder_occurrence``."""
    session = _upcoming_sessions(data)[0]
    return {
        "subject": f"Reminder: {data.offering.title} — {session.starts_at:%a %b %-d at %-I:%M %p}",
        "template_context": {
            "registration": data.registration,
            "session": session,
            "offering": data.offering,
            **_class_urls(data, data.registration),
        },
    }


# --- Guilds & Orientations -----------------------------------------------------


def _orientation_context(data: SampleData, **extra: Any) -> dict[str, Any]:
    """Reuses the real send helper's own context assembly (byte-identical cards)."""
    from membership.orientations import _context

    return _context(data.booking, **extra)


def orientation_member_context(data: SampleData) -> dict[str, Any]:
    """One builder for the request / confirmed / declined / cancelled member emails.

    The subject varies per template; the build step overrides it per entry key.
    """
    return {
        "subject": f"Orientation request received — {data.guild.name}",
        "template_context": _orientation_context(data),
    }


# Per-template subjects for the orientation member family (mirroring each send site).
ORIENTATION_SUBJECTS: dict[str, str] = {
    "orientation_request": "Orientation request received — {guild}",
    "orientation_confirmed": "Orientation confirmed — {guild}",
    "orientation_declined": "About your orientation request — {guild}",
    "orientation_cancelled": "Orientation cancelled — {guild}",
}


def orientation_moved_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations._emit_moved``: the old time a week before the slot."""
    from datetime import timedelta

    owner_name = data.booking.orientation_type.owner_name
    return {
        "subject": f"Your {owner_name} orientation has a new time",
        "template_context": _orientation_context(data, old_starts_at=data.booking.slot.starts_at - timedelta(days=7)),
    }


def orientation_no_show_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations.mark_no_show`` for a booking with no fee (no fee line)."""
    owner_name = data.booking.orientation_type.owner_name
    return {
        "subject": f"You missed your orientation for {owner_name}",
        "template_context": _orientation_context(data),
    }


def orientation_staff_note_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations.locked_out_message_email``: a guest's booking still ahead."""
    from membership.models import OrientationBookingMessage

    note = OrientationBookingMessage(booking=data.booking, body="Bring closed toe shoes. See you Saturday!")
    return {
        "subject": f"A message about your {data.booking.orientation_type.owner_name} orientation",
        "template_context": _orientation_context(data, staff_message=note, can_cancel=True, locked_out=True),
    }


def orientation_time_proposed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations.propose_orientation_time``: a time two days later."""
    from datetime import timedelta

    from membership.orientations import _action_url

    booking = data.booking
    owner_name = booking.orientation_type.owner_name
    return {
        "subject": f"A new time for your {owner_name} orientation",
        "template_context": _orientation_context(
            data,
            proposed_starts_at=booking.slot.starts_at + timedelta(days=2),
            accept_url=_action_url(booking, "accept_time", recipient=booking.member, proposal="1"),
            keep_url=_action_url(booking, "keep_time", recipient=booking.member, proposal="1"),
        ),
    }


def orientation_change_not_made_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations._emit_change_not_made``: an Orientor declined a time two days later."""
    from datetime import timedelta

    booking = data.booking
    return {
        "subject": f"Your {booking.orientation_type.owner_name} orientation keeps its time",
        "template_context": _orientation_context(
            data,
            asked_starts_at=booking.slot.starts_at + timedelta(days=2),
            because="The Orientors couldn't make the new time work.",
        ),
    }


def orientation_thankyou_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations.complete_orientation``.

    The sample guild leaves the thank-you copy blank, so this renders the STANDARD
    thank-you (the on-by-default copy) via the resolved_* fallbacks — what most members
    actually receive.
    """
    from membership.models import GuildOrientationSettings

    settings_obj = GuildOrientationSettings.objects.get(guild=data.guild)
    return {
        "subject": settings_obj.resolved_thankyou_subject,
        "template_context": _orientation_context(data, body=settings_obj.resolved_thankyou_body),
    }


def orientation_lead_request_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations._emit_lead_request``."""
    from membership.orientations import _absolute_url, _action_url

    return {
        "subject": f"New orientation request — {data.guild.name}",
        "template_context": _orientation_context(
            data,
            respond_url=_absolute_url(reverse("hub_orientation_respond", args=[data.booking.pk])),
            confirm_url=_action_url(data.booking, "confirm"),
            decline_url=_action_url(data.booking, "decline"),
        ),
    }


def discord_guilds_imported_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.discord_sync._send_import_confirmation``."""
    from membership.orientations import _absolute_url

    return {
        "subject": "Your Past Lives guilds are set up",
        "template_context": {
            "greeting_name": data.member.greeting_name,
            "guilds": [
                {"name": data.guild.name, "url": _absolute_url(reverse("hub_guild_detail", args=[data.guild.slug]))}
            ],
            "manage_url": _absolute_url(f"{reverse('hub_user_settings')}?tab=guilds"),
            "complete": True,
        },
    }


def guild_welcome_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.orientations.send_guild_welcome``.

    The sample guild leaves the welcome copy blank, so this renders the STANDARD welcome
    (the on-by-default copy) via the resolved_* fallbacks — what most members receive.
    """
    from membership.models import GuildOrientationSettings
    from membership.orientations import _guild_welcome_context

    settings_obj, _created = GuildOrientationSettings.objects.get_or_create(guild=data.guild)
    return {
        "subject": settings_obj.welcome_email_subject_resolved,
        "template_context": _guild_welcome_context(
            data.guild, data.member.display_name, settings_obj.welcome_email_body_resolved
        ),
    }


# --- Member wiki ----------------------------------------------------------------


def _sample_wiki_page(data: SampleData) -> Any:
    """An unsaved WikiPage with a slug, which is all both templates read off it.

    Unsaved on purpose: ``get_absolute_url`` only needs the slug, and the gallery should
    not leave rows behind in a database it shares with the other builders.
    """
    from membership.models import WikiPage

    return WikiPage(title="SawStop Table Saw", slug="sawstop-table-saw", kind=WikiPage.Kind.MACHINE)


def wiki_page_archived_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.models.WikiPage.send_archive_notice``."""
    from django.conf import settings as django_settings

    page = _sample_wiki_page(data)
    return {
        "subject": f'Your wiki page "{page.title}" was archived',
        "template_context": {
            "page": page,
            "author_name": data.member.greeting_name,
            "archiver": data.lead,
            "archiver_name": data.lead.display_name,
            "archiver_email": data.lead.primary_email,
            "reason": "The information here was replaced by the Bandsaw Safety page.",
            "page_url": f"{django_settings.MEMBER_BASE_URL}{page.get_absolute_url()}",
            "redirect_page": None,
            "redirect_url": "",
        },
    }


def wiki_proposal_declined_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.models.WikiPage.decline_proposal``."""
    from django.conf import settings as django_settings

    page = _sample_wiki_page(data)
    return {
        "subject": f'Your safety page "{page.title}" needs one change',
        "template_context": {
            "page": page,
            "author_name": data.member.greeting_name,
            "reviewer_name": data.lead.display_name,
            "reviewer_email": data.lead.primary_email,
            "note": "Add the dust mask requirement and say who to ask when the blade needs changing.",
            "edit_url": f"{django_settings.MEMBER_BASE_URL}{reverse('hub_wiki_edit', args=[page.slug])}",
            "page_url": f"{django_settings.MEMBER_BASE_URL}{page.get_absolute_url()}",
        },
    }


def wiki_guild_digest_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``send_wiki_guild_digest``, over one seeded page and one seeded miss.

    Seeded here rather than drawn from :class:`SampleData`, because the wiki is a later
    feature than the sample slice and no other card needs a wiki page.
    """
    from django.utils import timezone

    from membership.models import WikiPage, WikiSearchMiss
    from membership.wiki_guild import digest_subject, guild_digest_payload, previous_month_window

    month_start, month_end = previous_month_window()
    page = WikiPage.objects.create(
        title="SawStop Table Saw",
        kind=WikiPage.Kind.MACHINE,
        guild=data.guild,
        created_by=data.member,
        updated_by=data.member,
        body="<p>How to use the table saw safely.</p>",
        body_edited_at=timezone.now(),
    )
    WikiPage.objects.filter(pk=page.pk).update(created_at=month_start)
    WikiSearchMiss.objects.create(
        query="epoxy cure time",
        query_normalized="epoxy cure time",
        guild=data.guild,
        member=data.member,
    )
    WikiSearchMiss.objects.filter(guild=data.guild).update(created_at=month_start)
    payload = guild_digest_payload(data.guild, month_start=month_start, month_end=month_end)
    assert payload is not None
    return {"subject": digest_subject(data.guild, payload), "template_context": payload}


def kiln_use_report_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``send_kiln_use_report``, over a month of seeded firings (#1228).

    Seeded here rather than drawn from :class:`SampleData`, because no other card needs a
    firing: two bisque runs and a glaze run unloaded last month, with tickets from three
    makers, a list clay and an Other clay, studio, commercial and self made glazes, and one
    ticket with a size missing.
    """
    from decimal import Decimal

    from kiln.models import ClayOption, GlazeOption, KilnFiring, KilnTicket
    from kiln.services import kiln_use_email_context, kiln_use_report, kiln_use_subject
    from membership.wiki_guild import previous_month_window
    from tests.membership.factories import MemberFactory

    month_start, month_end = previous_month_window()
    unloaded = month_start + timedelta(days=9)
    stoneware = ClayOption.objects.create(name="Speckled Buff Stoneware", sort_order=1)
    porcelain = ClayOption.objects.create(name="Standard 365 Porcelain", sort_order=2)
    celadon = GlazeOption.objects.create(name="Ritual Celadon", sort_order=1)
    tenmoku = GlazeOption.objects.create(name="Ritual Tenmoku", sort_order=2)
    other_maker = MemberFactory(preferred_name="", full_legal_name="Sam Okafor")
    third_maker = MemberFactory(preferred_name="", full_legal_name="Jordan Pike")
    firings = {
        number: KilnFiring.objects.create(
            firing_type=firing_type,
            number=number,
            loaded_by=data.lead,
            loaded_at=unloaded - timedelta(days=1),
            unloaded_by=data.lead,
            unloaded_at=unloaded,
        )
        for number, firing_type in ((101, "bisque"), (102, "bisque"), (103, "glaze"))
    }

    def fired(firing: int, maker: Any, size: tuple[str, str, str] | None, quantity: int | None, **answers: Any) -> Any:
        dims = (
            dict(zip(("height_in", "width_in", "length_in"), (Decimal(d) for d in size), strict=True)) if size else {}
        )
        return KilnTicket.objects.create(
            maker=maker,
            status=KilnTicket.Status.FIRED,
            firing_type=firings[firing].firing_type,
            firing=firings[firing],
            fired_at=unloaded,
            quantity=quantity,
            **dims,
            **answers,
        )

    fired(101, data.member, ("4", "6", "6"), 4, clay=stoneware)
    fired(101, other_maker, ("10", "8", "8"), None, clay=porcelain)
    fired(102, third_maker, ("3", "4", "4"), 6, clay_other=True, clay_other_name="Laguna B-Mix")
    fired(102, data.member, None, 2, clay=stoneware)
    glazed = fired(103, data.member, ("4", "6", "6"), 2, clay=stoneware, glaze_studio=True, glaze_commercial=True)
    glazed.studio_glazes.set([celadon, tenmoku])
    fired(103, other_maker, ("10", "8", "8"), None, clay=porcelain, glaze_self_made=True)
    report = kiln_use_report(month_start, month_end)
    assert report is not None
    return {"subject": kiln_use_subject(report), "template_context": kiln_use_email_context(report)}


# --- Billing --------------------------------------------------------------------


def receipt_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.notifications.send_receipt``."""
    from billing.notifications import _member_url

    charge = data.charge
    return {
        "subject": f"Past Lives Makerspace — Receipt for ${charge.amount}",
        "template_context": {
            "member": data.member,
            "charge": charge,
            "entries": charge.entries.all().order_by("created_at"),
            "charged_at": charge.charged_at or timezone.now(),
            "billing_history_url": _member_url(reverse("hub_tab_history")),
        },
    }


def _gift_certificate() -> Any:
    """An issued certificate, unsaved: the two gift emails read only its fields."""
    from billing.models import GiftCertificate

    return GiftCertificate(
        amount_cents=5000,
        recipient_name="Sam Okafor",
        recipient_email="sam@example.com",
        message="Happy birthday! Go make something loud.",
        from_name="Tamsin",
        buyer_name="Tamsin Lee",
        buyer_email="tamsin@example.com",
        code="PL-7KQM-3VXA",
        issued_at=timezone.now(),
    )


def gift_certificate_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.gift_certificates.send_gift_certificate_emails``, the recipient's email."""
    from billing.gift_certificates import email_context

    certificate = _gift_certificate()
    return {
        "subject": f"{certificate.from_name} sent you a {certificate.amount_display} Past Lives gift certificate",
        "template_context": email_context(certificate),
    }


def gift_certificate_receipt_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.gift_certificates.send_gift_certificate_emails``, the buyer's receipt."""
    from billing.gift_certificates import email_context

    certificate = _gift_certificate()
    return {
        "subject": f"Your receipt: {certificate.amount_display} gift certificate for {certificate.recipient_name}",
        "template_context": email_context(certificate),
    }


def monthly_money_report_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.money_report.send_money_report``: last month's snapshot, the PDF attached (#1830)."""
    from datetime import date

    from billing.models import ReconciliationSnapshot
    from billing.money_report import MoneyReport

    first_of_month = timezone.localdate().replace(day=1)
    end = first_of_month - timedelta(days=1)
    start = date(end.year, end.month, 1)
    snapshot = ReconciliationSnapshot.objects.filter(period_start=start, period_end=end).first()
    if snapshot is None:
        snapshot = ReconciliationSnapshot.take(period_start=start, period_end=end)
    report = MoneyReport.for_snapshot(snapshot)
    return {"subject": report.subject, "template_context": report.email_context(pdf_attached=True)}


def charge_failed_admin_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.notifications.notify_admin_charge_failed``."""
    from billing.notifications import _member_url

    charge = data.charge
    return {
        "subject": f"[Billing] Failed charge for {data.member.display_name} — ${charge.amount}",
        "template_context": {
            "member": data.member,
            "charge": charge,
            "dashboard_url": _member_url(reverse("billing_admin_dashboard")),
        },
    }


# --- Announcements & Release ----------------------------------------------------


def monthly_update_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``core.monthly_update.MonthlyUpdate.render`` for an instructor: one line in each section."""
    from core.email_prefs import StopLink
    from core.events.registry import MONTHLY_UPDATE
    from core.monthly_update import Kind, Line, MonthlyUpdate, Placement, preview_tabs

    def line(slug: str, kind: str, text: str, placement: str, label: str = "") -> Line:
        url = f"https://{SITE_DOMAIN}/whats-new/?tab=members" if label else ""
        return Line(
            slug=slug,
            kind=kind,
            text=text,
            tabs=frozenset({"members"}),
            link_label=label,
            link_url=url,
            placement=placement,
        )

    update = MonthlyUpdate(
        subject="What's new in the Member Portal: November",
        preheader="Polls for every guild, and a calendar that shows everything.",
        month="November 2026",
        lines=(
            line("polls", Kind.FEATURE, "Guild leads can now send a poll to their guild.", Placement.BIG, "See how"),
            line("calendar", Kind.FEATURE, "Members can now filter the Calendar by guild.", Placement.BIG, "Open it"),
            line("donate", Kind.FEATURE, "The donate link now lives in the sidebar.", Placement.ALSO, "Open it"),
            line("signups", Kind.FIX, "Signups paid on the old class page show again.", Placement.FIXED),
        ),
        coming_soon="Booking a tool from your phone.",
        feedback=(
            f"Come to the next Member Portal Roundtable on [Wednesday, February 10 at 6:30 PM](https://{SITE_DOMAIN}/events/1/)."
            f"\n\nAnyone can send us feedback any time from [Feedback](https://{SITE_DOMAIN}/feedback/) at the bottom left of the portal."
        ),
    )
    tabs = preview_tabs("instructors")
    return {
        "subject": update.subject,
        "template_context": update.context(update.lines_for(tabs), StopLink.for_event(MONTHLY_UPDATE)),
    }


def monthly_update_ready_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``core.monthly_update.remind_admins`` for a month with 24 lines drafted."""
    subject = "The November Monthly Update is ready to send"
    return {
        "subject": subject,
        "template_context": {
            "subject": subject,
            "body": "24 changes from November are drafted. Trim it, send a test to yourself, then send it.",
            "page_url": f"https://{SITE_DOMAIN}/announcements/release/",
        },
    }


def release_context(data: SampleData) -> dict[str, Any]:
    """Kwargs for ``core.release_email.render_release_email`` (sample cards)."""
    from core.release_email import Card
    from plfog.version import VERSION

    return {
        "version": VERSION,
        "subject": "What's new at Past Lives",
        "preheader": "A quick tour of what just shipped.",
        "intro": "<p>We've just shipped an update — here's what's new.</p>",
        "cards": [
            Card(
                title="Book guild orientations from the guild page",
                bullets=[
                    "Pick a slot that works for you and get a calendar invite automatically.",
                    "Your guild's lead confirms with one click.",
                ],
            ),
            Card(
                title="Calendar",
                bullets=["Every guild meeting and community event, in one place."],
            ),
        ],
    }


def announcement_context(data: SampleData) -> dict[str, Any]:
    """Inputs for ``membership.models.build_announcement_email_html`` (composer sample)."""
    return {
        "title": "Studio closed for deep clean this Friday",
        "body": (
            "<p>The whole space is closed <strong>Friday from 9am to 3pm</strong> while we deep-clean "
            "the studios and service the kilns.</p>"
            "<p>Open studio resumes Friday evening — see you then!</p>"
        ),
    }


# --- System/Auth ----------------------------------------------------------------


def _auth_urls() -> dict[str, str]:
    domain = Site.objects.get_current().domain
    return {
        "login_url": f"https://{domain}/accounts/login/code/",
        "find_account_url": f"https://{domain}/find-account/",
        "signup_url": f"https://{domain}/accounts/signup/",
    }


def login_code_context(data: SampleData) -> dict[str, Any]:
    return {"email": MEMBER_EMAIL, "context": {"code": "824113"}}


def password_changed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.password_notices.send_password_notice``: the member changed their own password."""
    from membership import password_notices

    change = password_notices.CHANGED
    return {
        "subject": password_notices.subject(change),
        "template_context": password_notices.email_context(change, by_admin=False),
    }


def unknown_account_context(data: SampleData) -> dict[str, Any]:
    urls = _auth_urls()
    return {
        "email": "someone.new@example.com",
        "context": {
            "email": "someone.new@example.com",
            "find_account_url": urls["find_account_url"],
            "signup_url": urls["signup_url"],
        },
    }


def account_already_exists_context(data: SampleData) -> dict[str, Any]:
    urls = _auth_urls()
    return {
        "email": MEMBER_EMAIL,
        "context": {"email": MEMBER_EMAIL, "login_url": urls["login_url"]},
    }


def find_account_context(data: SampleData) -> dict[str, Any]:
    """Reproduces ``core.forms.FindAccountForm.send_login_email`` exactly (B2)."""
    member = data.member
    login_url = f"https://{Site.objects.get_current().domain}/accounts/login/"
    return {
        "subject": "Your Past Lives Account",
        "text_body": (
            f"Hi {member.greeting_name},\n\n"
            f"Your account email is: {member.primary_email}\n\n"
            f"You can log in here:\n{login_url}\n\n"
            f"If you didn't request this, you can safely ignore this email."
        ),
    }


# --- Facility tours (#948) -------------------------------------------------------


def _tour_booking(data: SampleData, **fields: Any) -> Any:
    """A visitor's booking on the sample guild lead's tour next week, as the booking page makes one."""
    from tests.tours.factories import TourBookingFactory, local

    day = timezone.localdate() + timedelta(days=7)
    return TourBookingFactory(
        guide=data.lead,
        starts_at=local(day, 16),
        party_size=2,
        visitor_name="Sam Rivera",
        visitor_email="sam.rivera@example.com",
        visitor_phone="503 555 0142",
        **fields,
    )


def _tour_visitor(data: SampleData, subject: str, **fields: Any) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_visitor_email``'s context and subject."""
    from tours.notify import short_when, visitor_context

    previous = fields.pop("previous_starts_at", None)
    staff = fields.pop("staff", None)
    booking = _tour_booking(data, **fields)
    # Every visitor email carries the calendar invite (#1510); only a No preference request's none.
    extra: dict[str, Any] = {"invite": True}
    if previous:
        extra["previous_when"] = "Tuesday, November 3 at 4:00 PM"
    if staff:
        # A staff move (#949): the guide's note to the visitor.
        extra.update(
            by_staff=True,
            note_label="A note from Gina",
            staff_message="Our 4:00 slot ran long, so I moved you to 5:00.",
        )
    return {
        "subject": subject.format(when=short_when(booking.starts_at)),
        "template_context": visitor_context(booking, **extra),
    }


def tour_visitor_confirmed_context(data: SampleData) -> dict[str, Any]:
    return _tour_visitor(data, "Your Past Lives tour is booked: {when}")


def tour_visitor_moved_context(data: SampleData) -> dict[str, Any]:
    return _tour_visitor(data, "Your Past Lives tour moved to {when}", sequence=1, previous_starts_at=True, staff=True)


def tour_visitor_new_time_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_proposal_email`` (#1283)."""
    from tours.notify import proposal_links, short_when, visitor_context, when_label

    booking = _tour_booking(data)
    proposed = booking.starts_at + timedelta(hours=1)
    booking.proposed_guide, booking.proposed_starts_at, booking.proposed_at = data.lead, proposed, timezone.now()
    return {
        "subject": f"Can your Past Lives tour move to {short_when(proposed)}?",
        "template_context": visitor_context(
            booking,
            proposed_when=when_label(proposed),
            new_guide_name="",
            staff_message="Our 4:00 slot runs long that day. Would 5:00 work instead?",
            note_label="A note from Mara",
            **proposal_links(booking),
        ),
    }


def tour_guide_answer_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guides_of_answer`` for an accepted new time (#1283)."""
    from tours.notify import guide_context, short_when, when_label

    booking = _tour_booking(data)
    previous = booking.starts_at - timedelta(hours=1)
    return {
        "subject": f"New tour time accepted: {short_when(booking.starts_at)}",
        "template_context": guide_context(
            booking, change="accepted", previous_when=when_label(previous), proposed_when=when_label(booking.starts_at)
        ),
    }


def tour_visitor_cancelled_context(data: SampleData) -> dict[str, Any]:
    from tours.models import TourBooking

    return _tour_visitor(data, "Your Past Lives tour on {when} is cancelled", status=TourBooking.Status.CANCELLED)


def tour_visitor_reminder_context(data: SampleData) -> dict[str, Any]:
    context = _tour_visitor(data, "Reminder: your Past Lives tour is {when}")
    context["tour_day"] = "today"
    return context


def tour_visitor_follow_up_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_follow_up`` (#1345): signed by the tour's guide."""
    from tours.notify import follow_up_context, follow_up_subject

    booking = _tour_booking(data)
    return {"subject": follow_up_subject(booking), "template_context": follow_up_context(booking, None)}


def tour_guide_booked_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_booked``."""
    from tours.notify import guide_context, short_when

    # With the booking questions answered (#32), as the guide reads them.
    booking = _tour_booking(
        data,
        pronouns="he/him",
        found_us_through="Someone told me about it!",
        referred_by="Jo Member",
        guest_notes="I throw pots at home and want a kiln, and other potters to learn from.",
    )
    return {"subject": f"New tour booked: {short_when(booking.starts_at)}", "template_context": guide_context(booking)}


def tour_visitor_declined_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_visitor_email`` for a decline no other guide could take (#1510)."""
    from tours.models import TourBooking
    from tours.notify import DECLINE_NOTE_LABEL

    context = _tour_visitor(data, "Your Past Lives tour on {when} is cancelled", status=TourBooking.Status.CANCELLED)
    context["template_context"].update(
        by_staff=True,
        note_label=DECLINE_NOTE_LABEL,
        staff_message="I am away that weekend. Saturday the 21st is open.",
    )
    return context


def tour_visitor_lapsed_context(data: SampleData) -> dict[str, Any]:
    from tours.models import TourBooking

    return _tour_visitor(data, "Your Past Lives tour on {when} is cancelled", status=TourBooking.Status.CANCELLED)


def tour_visitor_missed_you_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_missed_you`` (#1596): a visitor marked No show."""
    from tours.models import TourBooking
    from tours.notify import MISSED_YOU_SUBJECT, visitor_context

    booking = _tour_booking(data, status=TourBooking.Status.NO_SHOW)
    return {"subject": MISSED_YOU_SUBJECT, "template_context": visitor_context(booking)}


def tour_visitor_note_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_visitor_note``: a guide's note emailed to the visitor (#1274)."""
    context = _tour_visitor(data, "A message about your Past Lives tour on {when}")
    context["template_context"].update(
        note_label="A note from Gina",
        staff_message="Park on SE 9th and come in the front door. I'll meet you by the gallery wall.",
        can_change=True,
    )
    return context


def tour_guide_lapsed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_changed`` for a request that lapsed (#1166)."""
    from tours.models import TourBooking
    from tours.notify import guide_context, short_when

    booking = _tour_booking(data, status=TourBooking.Status.CANCELLED)
    return {
        "subject": f"Tour request lapsed: {short_when(booking.starts_at)}",
        "template_context": guide_context(booking, change="lapsed"),
    }


def tour_guide_handed_off_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_changed`` for a request handed to another free guide (#1409)."""
    from tours.models import TourBooking
    from tours.notify import guide_context, short_when

    booking = _tour_booking(data, status=TourBooking.Status.BOOKED)
    return {
        "subject": f"Tour request handed off: {short_when(booking.starts_at)}",
        "template_context": guide_context(booking, change="handed_off", new_guide_name="Alex"),
    }


def tour_guide_request_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_booked`` for a request (#1166)."""
    from tours.models import TourBooking
    from tours.notify import guide_context, request_url, short_when

    booking = _tour_booking(data, status=TourBooking.Status.PENDING)
    return {
        "subject": f"Tour request to confirm: {short_when(booking.starts_at)}",
        "template_context": guide_context(booking, request_url=request_url(booking)),
    }


def tour_guide_calendar_broken_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.calendar_sync.tell_guide_broken`` (#951)."""
    from tours.calendar_sync import broken_context
    from tours.models import TourCalendarConnection

    connection = TourCalendarConnection.objects.create(
        guide=data.lead,
        google_email="gina.guide@gmail.com",
        status=TourCalendarConnection.Status.BROKEN,
        broken_at=timezone.now(),
    )
    return {"subject": "Reconnect your Google Calendar for tours", "template_context": broken_context(connection)}


def tour_guide_trade_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_trade`` for a trade offered to a guide (#1308)."""
    from tours.notify import guide_context, request_url, short_when

    booking = _tour_booking(data)
    when = short_when(booking.starts_at)
    return {
        "subject": f"Tour trade offered: {when}",
        "template_context": guide_context(
            booking,
            change="offered",
            title="Tour trade offered",
            summary=f"Gina wants to trade you Sam Rivera's tour on {when}.",
            note="I have a class that afternoon. Thank you!",
            actor_name="Gina",
            request_url=request_url(booking),
        ),
    }


def tour_guide_checked_in_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_checked_in`` (#1362): the visitor checked in at the kiosk."""
    from django.utils import timezone

    from tours.notify import guide_context, request_url

    booking = _tour_booking(data)
    title = f"Your {timezone.localtime(booking.starts_at):%-I:%M} tour is here"
    return {
        "subject": title,
        "template_context": guide_context(booking, title=title, request_url=request_url(booking)),
    }


def tour_visitor_new_guide_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.send_new_guide_email`` (#1308)."""
    from tours.notify import guide_first_name, visitor_context

    booking = _tour_booking(data)
    return {
        "subject": f"Your Past Lives tour guide is now {guide_first_name(booking.guide)}",
        "template_context": visitor_context(booking),
    }


def tour_guide_changed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.notify.tell_guide_changed`` for a move within one guide's tours."""
    from tours.notify import guide_context, short_when, when_label

    booking = _tour_booking(data, sequence=1)
    previous = booking.starts_at - timedelta(days=2)
    return {
        "subject": f"Tour moved: {short_when(previous)} to {short_when(booking.starts_at)}",
        "template_context": guide_context(
            booking, change="moved", previous_when=when_label(previous), stays_with_guide=True
        ),
    }


# ── Cubby rentals (#978) ─────────────────────────────────────────────────────


def _cubby_rental(data: SampleData) -> Any:
    """B3 on the Glaze Wall, rented by the sample member at $22 (the guild asks $15), past due on its last charge."""
    from datetime import timedelta

    from django.utils import timezone

    from tests.membership.factories import CubbyFactory, CubbyRentalFactory, ShelfUnitFactory

    unit = ShelfUnitFactory(guild=data.guild, name="Glaze Wall")
    cubby = CubbyFactory(unit=unit, label="B3", size="12 x 12 x 16 in", floor_cents=1500, suggested_cents=2000)
    return CubbyRentalFactory(
        cubby=cubby,
        member=data.member,
        amount_cents=2200,
        payment_failed_at=timezone.now(),
        next_payment_attempt=timezone.now() + timedelta(days=3),
    )


def _cubby_context(data: SampleData, subject: str, **extra: Any) -> dict[str, Any]:
    from membership import cubby_rentals

    rental = _cubby_rental(data)
    manage_url = cubby_rentals._absolute_url(f"/cubbies/rentals/{rental.pk}/payment/")
    return {
        "subject": subject,
        "template_context": {**cubby_rentals._email_context(rental), "manage_url": manage_url, **extra},
    }


def cubby_rented_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.cubby_rentals.notify_rented``."""
    return _cubby_context(data, "B3 is yours")


def cubby_payment_failed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.cubby_rentals.notify_payment_failed``: declined today, Stripe tries again in 3 days."""
    from membership import cubby_rentals

    context = _cubby_context(data, "Your cubby payment didn't go through", charged="$22")
    rental = context["template_context"]["rental"]
    context["template_context"]["failed_on"] = cubby_rentals.date_display(rental.payment_failed_at)
    context["template_context"]["retry_line"] = cubby_rentals.retry_sentence(rental)
    return context


def cubby_rental_ended_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.cubby_rentals.notify_ended``."""
    return _cubby_context(data, "Your rental of B3 has ended")


def cubby_rental_refunded_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.cubby_rentals.notify_refunded``."""
    return _cubby_context(data, "You've been refunded for B3", refunded="$22")


def _sent_fine(data: SampleData) -> Any:
    """A fine for parts at cost and two hours of labor, written by the guild's lead, its notice just sent."""
    from decimal import Decimal

    from billing import fines
    from billing.models import Fine

    now = timezone.now()
    fine = fines.save_draft(
        Fine(
            member=data.member,
            guild=data.guild,
            issued_by=data.lead,
            source_of_authority=data.lead,
            incident_date=timezone.localdate(),
            description="The band saw was run with the guard up and the blade broke.",
            tier=Fine.Tier.DAMAGE,
            parts_cost=Decimal("40"),
            parts_payee=data.lead,
            labor_hours=Decimal("2"),
            labor_payee=data.lead,
        )
    )
    fine.sent_at, fine.contest_deadline = now, now + fines.CONTEST_WINDOW
    return fine


def fine_notice_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.fines.submit``'s notice."""
    from billing import fines

    fine = _sent_fine(data)
    return {
        "subject": f"You've been fined {fine.amount_display}",
        "template_context": fines.notice_context(fine),
    }


def fine_invoice_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``billing.fines.invoice`` for a fine nobody contested."""
    from billing import fines

    fine = _sent_fine(data)
    return {
        "subject": f"Invoice for your {fine.amount_display} fine",
        "template_context": fines.invoice_context(fine),
    }


def guild_staff_welcome_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.staff_onboarding.send_welcome``: the sample member now runs the sample guild."""
    from membership import staff_onboarding

    return {
        "subject": staff_onboarding.welcome_subject(data.guild),
        "template_context": staff_onboarding.email_context(data.member, data.guild),
    }


def permission_granted_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.permission_grants.send_permission_granted``: the guild's lead made the member a Tour Guide."""
    from membership import permission_grants
    from membership.models import AdminCapability

    grant = AdminCapability.Capability.TOUR_GUIDE
    return {
        "subject": permission_grants.granted_subject(grant, None),
        "template_context": permission_grants.email_context(data.member, grant, data.lead, None),
    }


def permission_granted_self_serve_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``tours.setup.become_tour_guide`` (#1278): the sample member made themselves a Tour Guide."""
    from membership import permission_grants
    from membership.models import AdminCapability

    grant = AdminCapability.Capability.TOUR_GUIDE
    return {
        "subject": permission_grants.granted_subject(grant, None),
        "template_context": permission_grants.email_context(data.member, grant, data.member, None),
    }


def guild_invite_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.guild_invites.notify_invited``: the guild's lead invited the sample member."""
    from membership import guild_invites
    from membership.models import GuildInvite

    invite = GuildInvite.objects.create(guild=data.guild, member=data.member, invited_by=data.lead)
    return {
        "subject": guild_invites.invited_subject(invite),
        "template_context": guild_invites.email_context(invite),
    }


def discord_reconnect_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.discord_reconnect.notify_nudged``: the sample member is linked but off the server."""
    from membership import discord_reconnect

    return {
        "subject": discord_reconnect.SUBJECT,
        "template_context": discord_reconnect.email_context(data.member),
    }


def council_notes_posted_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.council_notes.notify_posted``: the guild's lead posted the November Council Meeting notes."""
    from datetime import date

    from membership import council_notes
    from membership.models import GuildMeetingNote
    from membership.services.provisioning import provision_user_for_member
    from tests.membership.factories import MemberFactory

    poster = MemberFactory(preferred_name="Daisy", _pre_signup_email="daisy.council@example.com")
    provision_user_for_member(poster)
    poster.refresh_from_db()
    note = GuildMeetingNote.objects.create(
        guild=None, meeting_date=date(2026, 11, 19), title="November Council Meeting", created_by=poster.user
    )
    return {"subject": council_notes.subject(note), "template_context": council_notes.email_context(note)}


def guild_mailing_list_unsubscribed_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.guild_mailing_list.notify_unsubscribed``: a booster left the guild's mailing list."""
    from membership import guild_mailing_list
    from membership.models import GuildMailingListOptOut

    opt_out = GuildMailingListOptOut(guild=data.guild, email="booster@example.com")
    return {
        "subject": guild_mailing_list.subject(opt_out),
        "template_context": guild_mailing_list.email_context(opt_out),
    }


def council_meeting_reminder_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.council_reminders._send_email``: the Monday email before a Thursday Council Meeting."""
    from datetime import datetime, time

    from django.utils import timezone

    from hub.officer_home import NextCouncilMeeting
    from membership import council_reminders
    from membership.models import CouncilReminder

    start = timezone.make_aware(datetime(2027, 1, 21, 18, 30))
    meeting = NextCouncilMeeting(
        start=start,
        when="Thursday, January 21 · 6:30 to 8:00 pm",
        google_event_url="https://calendar.google.com/calendar/render",
        ics_url="/calendar/entries/1/event.ics",
        title="Guild Council Meeting",
        end=timezone.make_aware(datetime(2027, 1, 21, 20, 0)),
        location="Common Area",
    )
    reminder = CouncilReminder(channel=CouncilReminder.Channel.EMAIL, days_before=3, send_time=time(10, 0))
    return {
        "subject": council_reminders.email_subject(reminder, meeting),
        "template_context": council_reminders.email_context(reminder, meeting),
    }


def piece_sold_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``sell.notices.notify_sold``: the sample member's mug, made with a co-artist, sold for $28."""
    from decimal import Decimal

    from sell import notices
    from sell.models import PieceArtist, Sale, SaleArtist
    from tests.membership.factories import MemberFactory
    from tests.sell.factories import PieceFactory

    co_artist = MemberFactory(preferred_name="Ada", _pre_signup_email="ada.potter@example.com")
    piece = PieceFactory(created_by=data.member, title="Speckled Moon Mug", price=Decimal("28.00"))
    PieceArtist.objects.filter(piece=piece).update(share_percent=60)
    PieceArtist.objects.create(piece=piece, member=co_artist, share_percent=40)
    sale = Sale.objects.create(piece=piece, price=Decimal("28.00"), stripe_payment_intent_id="pi_gallery_piece_sold")
    row = SaleArtist.objects.create(sale=sale, member=data.member, share_percent=60)
    SaleArtist.objects.create(sale=sale, member=co_artist, share_percent=40)
    return {"subject": notices.subject(sale), "template_context": notices.email_context(row, notices.share_of(row))}


def piece_receipt_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``sell.notices.notify_sold``'s receipt: the sample member's mug, sold for $28 to a Shopper."""
    from decimal import Decimal

    from sell import notices
    from sell.models import Sale, SaleArtist
    from tests.sell.factories import PieceFactory

    piece = PieceFactory(created_by=data.member, title="Speckled Moon Mug", price=Decimal("28.00"))
    sale = Sale.objects.create(
        piece=piece,
        price=Decimal("28.00"),
        stripe_payment_intent_id="pi_gallery_piece_receipt",
        buyer_name="Sam Shopper",
        buyer_email="sam.shopper@example.com",
    )
    SaleArtist.objects.create(sale=sale, member=data.member, share_percent=100)
    return {"subject": notices.receipt_subject(sale), "template_context": notices.receipt_context(sale)}


def cubby_waitlist_opened_context(data: SampleData) -> dict[str, Any]:
    """Mirrors ``membership.cubby_waitlist.notify_opened``: B3 on the Glaze Wall opened, and the sample member was first in line."""
    from membership import cubby_waitlist
    from membership.models import CubbyWaitlistEntry
    from tests.membership.factories import CubbyFactory, ShelfUnitFactory

    unit = ShelfUnitFactory(guild=data.guild, name="Glaze Wall")
    cubby = CubbyFactory(unit=unit, label="B3", size="12 x 12 x 16 in", floor_cents=1500, suggested_cents=2000)
    entry = CubbyWaitlistEntry.objects.create(guild=data.guild, member=data.member)
    return {
        "subject": cubby_waitlist.opened_subject(cubby),
        "template_context": cubby_waitlist.email_context(entry, cubby),
    }
