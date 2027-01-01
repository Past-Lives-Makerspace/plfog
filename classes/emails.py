"""Outbound class-related emails."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.template.loader import render_to_string

from classes.marketing import came_from, credit_newsletter_click, they_said
from core import email as core_email
from core.urls_util import member_absolute_url
from django.urls import reverse
from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.contrib.auth.models import User

    from classes.models import ClassApproval, ClassOffering, ClassSession, Registration
    from core.events.emit import EmitResult
    from core.events.scheduler import ScheduledOccurrence
    from membership.models import Guild, Member


def _absolute_url(path: str) -> str:
    """Turn a relative path into an absolute URL using the book site base URL.

    Thin delegate — the public helper lives in :func:`core.urls_util.book_absolute_url`
    so other apps don't import a private classes helper. Kept for this module's
    many internal call sites.
    """
    from core.urls_util import book_absolute_url

    return book_absolute_url(path)


def _flat_text_email_html(text: str) -> str:
    """Wrap a plain-text notice body in the branded email shell.

    The instructor/admin new-registration notices assemble their bodies as plain text.
    Values are HTML-escaped, blank-line-separated blocks become paragraphs and single
    newlines become ``<br>``, so the result is the same dark branded card the rest of
    our emails use instead of a bare plain-text message. A URL or address in the text
    becomes a link: escaped as plain text, the Admins' "View the class:" URL could not
    be clicked (2026-12-29).
    """
    from django.utils.html import urlize

    from core.events.templates import wrap_email_html

    blocks = [block for block in text.split("\n\n") if block.strip()]
    fragment = "".join("<p>" + urlize(block, autoescape=True).replace("\n", "<br>") + "</p>" for block in blocks)
    return wrap_email_html(fragment)


def send_registration_confirmation(registration: "Registration", *, period: str = "") -> None:
    """Emit a registrant's confirmation: the rich confirmation email + one in-app row.

    ``period`` overrides the ``reg:{pk}:confirmation`` dedupe period. A staff Restore (#1450)
    passes its own, because the signup's first confirmation has already spent the default.

    Sent on payment success (paid classes) or immediately on submit (free classes).
    Idempotent at the call site — the webhook handler skips already-confirmed
    registrations before calling this.

    One ``registration_confirmed`` event replaces the old dedicated send + the model's
    suppressed in-app ``dispatch``: the preserved confirmation shell (sessions,
    self-serve link, footer) goes to ``registration.email`` via ``email_to`` (raw,
    guest/alias-safe), while the ``registrant`` resolver posts the in-app "Registration
    confirmed" row to the member's linked user — exactly the recipients as before, now
    via a single path so there is never a second email or a duplicate bell row.
    """
    from classes.eventbrite_finish import needs_finishing
    from classes.models import ClassSettings

    if registration.is_gift:
        # A gift's recipient gets the gift email in place of this one; its buyer has the order's receipt (#1671).
        send_gift_emails(registration, period=period)
        return
    # A seat someone booked for this person in a group order (#1671): the confirmation names who booked it,
    # shows no money (the buyer's), and asks them to sign their own waiver from their page.
    booked_by = registration.booked_by
    settings_obj = ClassSettings.load()
    offering = registration.class_offering
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    self_serve_path = reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    self_serve_url = _absolute_url(self_serve_path)
    class_url = offering.public_url
    template_context = {
        "registration": registration,
        "offering": offering,
        "upcoming_sessions": upcoming_sessions,
        "self_serve_url": self_serve_url,
        "class_url": class_url,
        "amount_paid_cents": 0 if booked_by is not None else registration.amount_paid_cents,
        "amount_paid_dollars": f"{registration.amount_paid_cents / 100:.2f}",
        "booked_by": booked_by,
        "needs_waiver": booked_by is not None and needs_finishing(registration),
        # A seat can be confirmed with money still owed: staff rescuing a signup whose
        # checkout never finished, or a waitlister promoted at a price. Both templates
        # already hide the "paid" block at zero, so without this the email would confirm
        # the seat and say nothing at all about the balance the studio expects.
        "balance_due_cents": 0 if booked_by is not None else registration.balance_due_cents,
        "balance_due_dollars": f"{registration.balance_due_cents / 100:.2f}",
        "footer": settings_obj.confirmation_email_footer,
    }

    from core.events.senders import emit_with_email_shell

    emit_with_email_shell(
        "registration_confirmed",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"You're confirmed for {offering.title}",
        text_template="classes/emails/confirmation.txt",
        html_template="classes/emails/confirmation.html",
        template_context=template_context,
        in_app_title="Registration confirmed",
        in_app_body=offering.title,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        period=period or f"reg:{registration.pk}:confirmation",
    )


ORDER_RECEIPT_EVENT = "classes.order_receipt"
"""The buyer's one receipt for an order of seats someone else takes, a gift or a group seat (#1671); ``core.events.registry``."""


def _absolute_photo_url(url: str) -> str:
    """A photo URL a mail client can load: storage URLs are already absolute, a local ``/media/`` one is not."""
    return _absolute_url(url) if url.startswith("/") else url


def gift_email_context(registration: Registration) -> dict[str, object]:
    """The recipient's gift email: who gave it, their note, the class, when, where, what to bring, how to manage it.

    No price anywhere: it is a gift. ``balance_due_cents`` decides whether it may say the seat is paid
    for (a staff confirm of an unfinished gift can leave money owed, which the buyer is asked for).
    ``needs_waiver`` asks the recipient to sign their own waiver and answer the class questions from
    their page: the buyer signs only their own (#1671).
    """
    from classes.eventbrite_finish import needs_finishing

    offering = registration.class_offering
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    return {
        "registration": registration,
        "gift": registration.gift,
        "offering": offering,
        "upcoming_sessions": upcoming_sessions,
        "photo_url": _absolute_photo_url(offering.card_photo_url),
        "self_serve_url": _absolute_url(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ),
        "class_url": offering.public_url,
        "balance_due_cents": registration.balance_due_cents,
        "needs_waiver": needs_finishing(registration),
    }


def order_receipt_context(rows: Sequence[Registration]) -> dict[str, object]:
    """The buyer's receipt for an order (#1671): the class, each person, then what it cost and how each part was paid.

    Cents throughout, summed over the seats. ``code_cents`` is the part a gift code paid and ``credit_cents``
    the buyer's own credit; the card paid what is left of the paid total, and anything still owed is shown
    too. Each person is named, never linked: their page can cancel their seat, so no token is in it.
    """
    from billing.models import Credit
    from django.db.models import Sum

    offering = rows[0].class_offering
    code_lines = Credit.objects.dollars().filter(registration__in=rows, kind=Credit.Kind.SPENT, member__isnull=True)
    code_cents = -int(code_lines.aggregate(total=Sum("amount"))["total"] or 0)
    all_credit_cents = sum(row.credit_cents for row in rows)
    paid_cents = sum(row.amount_paid_cents for row in rows)
    balance_due_cents = sum(row.balance_due_cents for row in rows)
    card_cents = paid_cents - all_credit_cents
    credit_cents = all_credit_cents - code_cents
    # Where a refund goes back, in the order the parts were paid: each to where it came from (#1490 part 4b).
    places = [
        place
        for cents, place in ((card_cents, "your card"), (credit_cents, "your My Tab"), (code_cents, "the gift code"))
        if cents
    ]
    total_cents = paid_cents + balance_due_cents
    lead = rows[0]
    return {
        "offering": offering,
        "option_summary": lead.option_summary,  # one option for the whole order (#1842)
        "buyer_first_name": lead.payer_first_name,
        "order_number": lead.order_number,
        "ordered_on": lead.confirmed_at or lead.registered_at,
        "people": [{"name": row.full_name, "you": not row.paid_by_someone_else, "gift": row.is_gift} for row in rows],
        "seat_count": len(rows),
        "seat_cents": total_cents // len(rows),
        "refund_to": " and ".join([", ".join(places[:-1]), places[-1]] if len(places) > 1 else places),
        "first_session": offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at").first(),
        "photo_url": _absolute_photo_url(offering.card_photo_url),
        "class_url": offering.public_url,
        "price_cents": total_cents,
        "credit_cents": credit_cents,
        "code_cents": code_cents,
        "card_cents": card_cents,
        "balance_due_cents": balance_due_cents,
        "paid_cents": paid_cents,
    }


def send_order_receipt(rows: Sequence[Registration], *, key: str) -> None:
    """Email the buyer one receipt for an order's seats (#1671), once: its delivery is keyed on ``key``.

    ``key`` is the order's Checkout Session id, or ``free:<first seat's pk>`` for an order credit or a
    code covered whole. Goes only by ``email_to`` to the buyer, who may have no account.
    """
    from core.events.senders import emit_with_email_shell

    lead = rows[0]
    offering = lead.class_offering
    seats = len(rows)
    emit_with_email_shell(
        ORDER_RECEIPT_EVENT,
        target=lead,
        context={"member": None},
        subject=f"Your receipt: {offering.title}, {seats} seat{'' if seats == 1 else 's'}",
        text_template="classes/emails/order_receipt.txt",
        html_template="classes/emails/order_receipt.html",
        template_context=order_receipt_context(rows),
        email_to=lead.payer_email,
        period=f"order:{key}",
        recipient_user_ids=set(),
        log_activity=False,
    )


def send_gift_emails(registration: Registration, *, period: str = "") -> None:
    """Emit a gifted seat's email at confirm: the recipient's gift email (#1490 part 6).

    The gift email is the recipient's confirmation, so it rides ``registration_confirmed`` with its
    bell row to the recipient's member, as a confirmation does, once per period. The buyer's receipt is
    the order's (:func:`send_order_receipt`, #1671). A staff Restore passes its own ``period``.
    """
    from core.events.senders import emit_with_email_shell

    gift = registration.gift
    offering = registration.class_offering
    url = reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    emit_with_email_shell(
        "registration_confirmed",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"{gift.buyer_first_name} gave you a class: {offering.title}",
        text_template="classes/emails/gift.txt",
        html_template="classes/emails/gift.html",
        template_context=gift_email_context(registration),
        in_app_title="You've been given a class",
        in_app_body=offering.title,
        url=url,
        email_to=registration.email,
        period=period or f"reg:{registration.pk}:gift",
    )


def _welcome_email_bodies(offering: "ClassOffering", *, greeting_name: str, self_serve_url: str) -> tuple[str, str]:
    """Render the (text, html) bodies for an instructor's welcome email."""
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    class_url = offering.public_url
    context = {
        "offering": offering,
        "greeting_name": greeting_name,
        "upcoming_sessions": upcoming_sessions,
        "self_serve_url": self_serve_url,
        "class_url": class_url,
        "body": offering.welcome_email_body,
    }
    text_body = render_to_string("classes/emails/welcome.txt", context)
    html_body = render_to_string("classes/emails/welcome.html", context)
    return text_body, html_body


def send_class_welcome_email(registration: "Registration") -> None:
    """Send the instructor-authored welcome email to a newly-confirmed registrant.

    Best-effort and a no-op unless the class's welcome email is enabled and has a
    subject + body (``welcome_email_ready``). Called right after the order
    confirmation on the free-class and paid-webhook confirmation paths, so it
    reaches only people who are actually in the class (never waitlist joins).
    """
    offering = registration.class_offering
    if not offering.welcome_email_ready:
        return
    self_serve_url = _absolute_url(reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}))
    text_body, html_body = _welcome_email_bodies(
        offering, greeting_name=registration.first_name, self_serve_url=self_serve_url
    )
    core_email.send(
        to=registration.email,
        subject=offering.welcome_email_subject,
        trigger_kind="classes.welcome_email",
        text_body=text_body,
        html_body=html_body,
        best_effort=True,
    )


def send_class_welcome_email_test(offering: "ClassOffering", recipient_email: str) -> None:
    """Send a test render of a class's welcome email to one address (the editor)."""
    text_body, html_body = _welcome_email_bodies(
        offering, greeting_name="there", self_serve_url=_absolute_url(reverse("classes:public_list"))
    )
    core_email.send(
        to=recipient_email,
        subject=f"[Test] {offering.welcome_email_subject}",
        trigger_kind="classes.welcome_email_test",
        text_body=text_body,
        html_body=html_body,
        best_effort=True,
    )


def instructor_row_values(registration: "Registration", context: dict[str, Any]) -> dict[str, str]:
    """The instructor notice's Paid and Spots filled rows as the shared row partial shows them.

    ``context`` is the notice's own (``amount_paid``, ``spots_filled``, ``capacity``, ``minimum_signups``).
    """
    if registration.is_gifted:
        giver = registration.gifted_by
        paid = f"Gifted by {giver.staff_label}, free seat" if giver is not None else "Gifted, free seat"
    else:
        paid = f"${context['amount_paid']}"
    minimum = context["minimum_signups"]
    return {
        "paid_label": paid,
        "spots_line": f"{context['spots_filled']}/{context['capacity']}",
        "minimum_note": (
            f"Needs {minimum} to run. If fewer are confirmed once registration closes, "
            "the class is cancelled and everyone is refunded."
        )
        if minimum
        else "",
    }


def emit_instructor_new_registration(registration: "Registration") -> None:
    """Emit the instructor's new-registration notice: flat email + in-app row, one event.

    The flat email body is preserved exactly and addressed to every instructor's
    ``primary_email`` (which may be an alias differing from the login email); the
    in-app rows go to the instructors the ``instructor`` resolver finds, one each
    (#686). No-op when the offering has nobody listed.
    """
    from core.events.channels import Message
    from core.events.emit import emit
    from core.events.registry import Channel

    # A newsletter click the link's tags lost is credited before either sign-up email names the source.
    credit_newsletter_click(registration)
    offering = registration.class_offering
    instructors = offering.instructor_list
    if not instructors:
        return
    subject = f"New registration: {registration.display_name} for {offering.title}"
    # The teach pages are on the members host only: on the classes host they 404 (MEMBER_ONLY_PATH_PREFIXES).
    manage_url = member_absolute_url(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk}))
    template_context = {
        "registration": registration,
        "offering": offering,
        "class_url": offering.public_url,
        "manage_url": manage_url,
        "amount_paid": f"{registration.amount_paid_cents / 100:.2f}",
        # The piece of marketing that brought them; the running total stays in the Admins' copy, since
        # it counts every class's sign-ups.
        "came_from": came_from(registration),
        "they_said": they_said(registration),
        "spots_filled": offering.seats_taken,
        "capacity": offering.capacity,
        "minimum_signups": offering.minimum_signups if offering.minimum_signups_at_stake else None,
    }
    template_context.update(instructor_row_values(registration, template_context))
    # No trigger_kind → emit labels the audit row with the event key
    # (instructor_new_registration), one vocabulary so the log joins to the event + prefs.
    email_message = Message(
        title=subject,
        body=render_to_string("classes/emails/instructor_new_registration.txt", template_context),
        url=manage_url,
        html_body=render_to_string("classes/emails/instructor_new_registration.html", template_context),
    )
    emit(
        "instructor_new_registration",
        context={"offering": offering},
        title="New registration",
        body=offering.title,
        url=manage_url,
        messages={Channel.EMAIL: email_message},
        # Every instructor's own address (#686); one with no address gets the bell row alone.
        email_to=[member.primary_email for member in instructors if member.primary_email] or None,
        period=f"reg:{registration.pk}:instructor_notice",
    )


#: How long the subject's class title may run before it is cut at a word, so the date, seats and price
#: still show on a phone's inbox line (about 50 characters before it truncates).
_SUBJECT_TITLE_CHARS = 36
#: What every Admins' new registration subject starts with, ahead of the class facts.
_SUBJECT_PREFIX = "New Registration! "
#: How many session lines the email lists before it says "and N more".
_DATE_LINES_SHOWN = 4
#: Hidden characters after the preheader, so the inbox preview stops there instead of pulling in body text.
_PREHEADER_PADDING = 60


def _money(cents: int) -> str:
    """ "$125.00", the way the email's rows show an amount."""
    return f"${cents / 100:,.2f}"


def _short_money(cents: int) -> str:
    """ "$125", or "$125.50" when there are cents: the subject has no room for ".00"."""
    return f"${cents // 100:,}" if cents % 100 == 0 else _money(cents)


def _short_title(title: str) -> str:
    """The class title cut at a word to fit the subject, with an ellipsis when cut."""
    if len(title) <= _SUBJECT_TITLE_CHARS:
        return title
    cut = title[: _SUBJECT_TITLE_CHARS + 1].rsplit(" ", 1)[0].rstrip(" ,:;-")
    return f"{cut}…"


def _subject_date(offering: "ClassOffering") -> str:
    """ "Sat Jan 10", "+N" when more sessions follow; "Flexible" for a booked-with-the-instructor class; else ""."""
    from django.utils.formats import date_format
    from django.utils.timezone import localtime

    if offering.is_flexible:
        return "Flexible"
    starts = list(offering.sessions.order_by("starts_at").values_list("starts_at", flat=True))
    if not starts:
        return ""
    first = date_format(localtime(starts[0]), "D M j")
    return f"{first} +{len(starts) - 1}" if len(starts) > 1 else first


def _seats_line(offering: "ClassOffering") -> str:
    """ "2 of 4 left", "FULL", or "" for a flexible class, which has no seat cap."""
    left = offering.spots_remaining
    if left is None:
        return ""
    return "FULL" if left == 0 else f"{left} of {offering.capacity} left"


def _minimum_line(offering: "ClassOffering") -> str:
    """ "Needs 2 more to run by Fri Jan 9" while the minimum can still cancel the class and is not met; else ""."""
    from django.utils.formats import date_format
    from django.utils.timezone import localtime

    minimum = offering.minimum_signups
    if not minimum or not offering.minimum_signups_at_stake:
        return ""
    short = minimum - offering.confirmed_signup_count
    if short <= 0:
        return ""
    closes_at = offering.registration_closes_at
    by = f" by {date_format(localtime(closes_at), 'D M j')}" if closes_at and closes_at > timezone.now() else ""
    return f"Needs {short} more to run{by}"


def _list_price_cents(registration: "Registration") -> int:
    """What the seat costs before any code, sale or credit: the option's price as picked, else the class's."""
    return registration.option_price_cents or registration.class_offering.price_cents


def _paid(registration: "Registration") -> tuple[str, str, str]:
    """The Paid row as ``(subject word, html, text)``: a bold amount with any code and list price, Free, or a gift."""
    from django.utils.html import format_html

    if registration.is_gifted:
        giver = registration.gifted_by
        text = f"Gifted by {giver.staff_label} (free seat)" if giver is not None else "Gifted (free seat)"
        return "Gift", text, text
    paid = registration.amount_paid_cents
    list_cents = _list_price_cents(registration)
    gift = registration.gift_or_none
    if paid == 0 and list_cents == 0:
        return "Free", "Free", "Free"
    parts = [_money(paid)]
    if registration.discount_code is not None:
        parts.append(f"code {registration.discount_code.code}")
    if paid < list_cents:
        parts.append(f"list price {_money(list_cents)}")
    if registration.credit_cents:
        parts.append(f"{_money(registration.credit_cents)} of it from credit")
    if registration.balance_due_cents:
        parts.append(f"{_money(registration.balance_due_cents)} still owed")
    if gift is not None:
        buyer = f"{gift.buyer_first_name} {gift.buyer_last_name}".strip()
        parts.append(f"a gift from {buyer}" if registration.is_gift else f"booked by {buyer}")
    word = _short_money(paid) + (" gift" if registration.is_gift else "")
    html = format_html('<strong style="color: #092E4C;">{}</strong>{}', parts[0], "".join(f" · {p}" for p in parts[1:]))
    return word, html, " · ".join(parts)


def _account_tag(registration: "Registration") -> str:
    """ "Member" for an active membership, "Has an account" for any other linked account, else ""."""
    from membership.models import Member

    member = registration.member
    if member is None:
        return ""
    return "Member" if member.status == Member.Status.ACTIVE else "Has an account"


def _row(label: str, html: Any, text: str, note: str = "") -> dict[str, Any]:
    """One labeled row: ``value`` is escaped HTML for the HTML email, ``text`` the same fact for the text part."""
    return {"label": label, "value": html, "text": text, "note": note}


def _detail_rows(registration: "Registration", paid_html: Any, paid_text: str) -> list[dict[str, Any]]:
    """Who, Seats, Paid, Order, Newsletter, and Status only when it is not Confirmed: the email's labeled rows."""
    from django.utils.html import format_html

    from classes.models import RegistrationStatus

    tag = _account_tag(registration)
    tag_html = (
        format_html(
            ' <span style="display: inline-block; padding: 1px 8px; border-radius: 10px; background-color: #e6eef5;'
            ' color: #0d4876; font-size: 12px; font-weight: 700;">{}</span>',
            tag,
        )
        if tag
        else ""
    )
    email_link = format_html(
        '<a href="mailto:{0}" style="color: #0d4876; text-decoration: underline;">{0}</a>', registration.email
    )
    if registration.full_name:
        who_html = format_html("<strong>{}</strong>{}<br>{}", registration.full_name, tag_html, email_link)
        who_text = f"{registration.full_name} <{registration.email}>"
    else:
        who_html = format_html("{}{}", email_link, tag_html)
        who_text = registration.email
    seats = str(registration.places) + (f" · {registration.option_name}" if registration.option_name else "")
    rows = [
        _row("Who", who_html, who_text + (f" · {tag}" if tag else "")),
        _row("Seats", seats, seats),
        _row("Paid", paid_html, paid_text),
    ]
    if registration.is_eventbrite and registration.eventbrite_order_id:
        order = f"Eventbrite order {registration.eventbrite_order_id}"
    else:
        order = registration.order_number
    if order:
        rows.append(_row("Order", order, order))
    if not registration.is_gifted:
        newsletter = "Yes" if registration.wants_newsletter else "No"
        rows.append(_row("Newsletter", newsletter, newsletter))
    if registration.status != RegistrationStatus.CONFIRMED:
        status = registration.get_status_display()
        rows.append(_row("Status", format_html("<strong>{}</strong>", status), status))
    return rows


def admin_registration_context(registration: "Registration") -> dict[str, Any]:
    """Everything the Admins' new registration email shows, in the order it shows it (Morlock, 2026-12-29).

    The subject opens with "New Registration!" and then the facts an Admin scans an inbox for, "Intro to
    Block Printing · Sat Jan 10 · 2 of 4 left · $125", each part left out when the class has none. The preheader, the inbox's preview
    line, says who booked and where from. Rows carry both an escaped HTML value and the text part's words,
    so the two parts say the same facts in the same order.
    """
    from classes.marketing import came_from_tally

    offering = registration.class_offering
    paid_word, paid_html, paid_text = _paid(registration)
    seats_line = _seats_line(offering)
    # "New Registration!" comes first so it is the first thing the phone's notification shows (Morlock, 2026-12-30).
    subject = _SUBJECT_PREFIX + " · ".join(
        part for part in (_short_title(offering.title), _subject_date(offering), seats_line, paid_word) if part
    )

    tracking = came_from(registration)
    said = they_said(registration)
    tally = came_from_tally(registration)
    tally_line = ""
    if tally is not None:
        count, cents = tally
        tally_line = f"That source so far: {count} sign-up{'' if count == 1 else 's'}, {_money(cents)}"
    who = registration.first_name or registration.email
    if tally is not None:
        preheader = (
            f"{who} booked via {tracking} · {tally[0]} sign-up{'' if tally[0] == 1 else 's'} from that source so far"
        )
    else:
        preheader = f"{who} booked · no tracked link · they said {said}"

    all_dates = offering.date_lines
    return {
        "subject": subject,
        "preheader": preheader,
        "preheader_padding": range(_PREHEADER_PADDING),
        "offering": offering,
        "class_url": offering.public_url,
        "roster_url": member_absolute_url(reverse("classes:teach_class_registrations", kwargs={"pk": offering.pk})),
        "settings_url": member_absolute_url("/settings/?tab=notifications"),
        "date_lines": all_dates[:_DATE_LINES_SHOWN],
        "more_dates": max(0, len(all_dates) - _DATE_LINES_SHOWN),
        "instructor_names": offering.staff_instructor_names,
        "seats_line": seats_line,
        "seats_full": seats_line == "FULL",
        "minimum_line": _minimum_line(offering),
        "rows": _detail_rows(registration, paid_html, paid_text),
        "paid_text": paid_text,
        "found_rows": [
            _row("Tracking", tracking, tracking),
            _row("They said", said, said),
        ],
        "tally_line": tally_line,
    }


def send_admin_registration_notification(registration: "Registration") -> None:
    """Emit the Admins' copy of a new registration: one email at once, no in-app row.

    Its own event, ``class_registration_admin_notice`` (#524), so it has a row under
    Admin / Permissions and each Admin's Email switch decides; it used to ride the
    instructor's ``instructor_new_registration`` key to a fixed address list. The
    ``fog_admins`` resolver picks the people and each gets the email at their
    notification address. The event declares no bell, so admins get the email only.
    #894 part 4 moved it into the 8 AM staff digest; Felix made it instant again on
    2026-11-17. The body is ``admin_new_registration.{html,txt}`` over
    :func:`admin_registration_context` (2026-12-29).
    """
    from core.events.senders import emit_flat_email

    credit_newsletter_click(registration)  # a no-op when the instructor's email already asked
    context = admin_registration_context(registration)
    emit_flat_email(
        "class_registration_admin_notice",
        target=registration,
        subject=context["subject"],
        text_body=render_to_string("classes/emails/admin_new_registration.txt", context),
        html_body=render_to_string("classes/emails/admin_new_registration.html", context),
        period=f"reg:{registration.pk}:admin_notice",
    )


def _emit_review_request(
    offering: "ClassOffering",
    row: "ClassApproval",
    *,
    role_label: str,
    guild: "Guild | None",
    instructor_name: str,
    period: str = "",
    digest_note: str = "",
    recipient_user_ids: set[int] | None = None,
    guildless: bool = False,
) -> "EmitResult":
    """Emit the stage-one ``class_review_requested`` event: digest line + in-app row.

    ``period`` defaults to the one-shot request bucket; the Remind lead action passes a
    dated bucket so a reminder queues once per day and dedupes after that, and a
    ``digest_note`` ("Reminded by ...") that replaces the gate's one line in the digest.

    The event is a digest event (#894): each reviewer's email waits for the 8 AM staff
    digest as one line (the subject, the bell's one line, the review link), and drops out
    if the gate is decided first. The bell row still appears at once.

    The reviewer email is the preserved ``review_request.{txt,html}`` shell (tokenized
    ``/classes/review/<token>/`` link). Email, bell, push and Discord DM all go to the
    event's ``GUILD_LEADERSHIP_OR_CLASS_APPROVERS`` resolver against ``guild`` and
    ``offering``: the guild's lead and Class Reviewers for a guild-led class (#816), a
    reviewer who teaches the class included (#883), and the CMS Administrators
    (capability holders) for a lead-less one. Each person's own switches decide (#524), and
    the email goes to their notification address; a reviewer with no login gets nothing.

    ``recipient_user_ids`` replaces that audience, and ``guildless`` swaps in the copy that
    asks a guild's reviewer to take a class with no guild (#1804,
    :func:`send_admin_review_request`).
    """
    from core.events.channels import Message
    from core.events.senders import emit_with_email_shell

    review_path = reverse("classes:class_review", kwargs={"token": row.token})
    review_url = _absolute_url(review_path)
    guild_name = guild.name if guild is not None else ""
    template_context = {
        "offering": offering,
        "approval": row,
        "review_url": review_url,
        "role_label": role_label,
        "guildless": guildless,
    }
    subject = f"Review request: {offering.title}"
    if guildless:
        from billing.models import BillingSettings

        # The digest line is what reaches the reviewer's inbox (#894), so it says it all (#1804).
        percent = BillingSettings.load().class_guild_percent
        template_context["guild_percent"] = percent
        in_app_body = (
            f"{instructor_name} submitted a class with no guild yet. Move it into your guild from its review "
            f"page, and your guild supports the instructor and earns {percent.normalize():f}% of its sales."
        )
    elif guild is not None:
        in_app_body = f"{instructor_name} in the {guild_name} Guild requests approval for their upcoming class dates."
    else:
        in_app_body = f"{instructor_name} requests approval for their upcoming class dates."
    return emit_with_email_shell(
        "class_review_requested",
        target=offering,
        context={"guild": guild, "offering": offering},
        subject=subject,
        text_template="classes/emails/review_request.txt",
        html_template="classes/emails/review_request.html",
        template_context=template_context,
        in_app_title="A class needs your review",
        in_app_body=in_app_body,
        url=review_path,
        period=period or f"approval:{row.pk}:request",
        digest_message=Message(title=subject, body=digest_note or in_app_body, url=review_url),
        recipient_user_ids=recipient_user_ids,
    )


def class_has_reachable_reviewer(offering: "ClassOffering") -> bool:
    """Whether anyone who reviews ``offering`` for its guild can be sent a review request.

    The request goes through the ``class_review_requested`` resolver, which reaches only
    the guild's lead and Class Reviewers (#816) with a login and an email, a reviewer who
    teaches the class included (#883). A class with nobody there to ask, or
    only people the event system cannot reach, has nobody to remind: the admin queue
    offers "Review it yourself" and Remind lead refuses, instead of claiming a reminder
    went out.
    """
    from core.events import resolvers

    guild = offering.category.guild if offering.category_id else None
    return guild is not None and bool(resolvers.guild_class_reviewers({"guild": guild}))


def reminded_names(result: "EmitResult") -> list[str]:
    """The display names of everyone ``result`` actually delivered to, in delivery order.

    Remind lead's toast names each person reminded (#816); a person reached on several
    channels is named once, and someone skipped as already reminded today is not named.
    """
    from membership.models import Member

    user_ids = list(dict.fromkeys(user_id for user_id, _channel in result.delivered))
    by_user = {member.user_id: member for member in Member.objects.filter(user_id__in=user_ids)}
    return [by_user[user_id].display_name for user_id in user_ids if user_id in by_user]


def send_guild_lead_review_reminder(row: "ClassApproval", *, reminded_by: "User") -> "EmitResult | None":
    """Remind lead: queue the open gate again for the reviewers' next digest, once per day.

    Sends no email (#894). The same ``class_review_requested`` bell row as the original
    request, and a digest line reading "Reminded by <name>" (the person who clicked, or
    the class's instructors for an account with no member row) that takes the gate's
    place in the next 8 AM digest. The dated period ``approval:{pk}:reminder:{today}``
    puts a second click the same day in ``EmitResult.skipped_duplicates``, and tomorrow's
    click queues again. The instructor explainer is deliberately NOT re-sent (the
    instructor already knows). Returns ``None`` when the class has nobody left to remind
    (:func:`class_has_reachable_reviewer`).
    """
    offering = row.class_offering
    if not class_has_reachable_reviewer(offering):
        return None
    guild = offering.category.guild
    instructor_name = offering.staff_instructor_names or "An instructor"
    from core.models import EventDelivery

    today = timezone.localdate().isoformat()
    member = getattr(reminded_by, "member", None)
    reminder_name = member.staff_label if member is not None else instructor_name
    return _emit_review_request(
        offering,
        row,
        role_label="Guild Lead",
        guild=guild,
        instructor_name=instructor_name,
        period=f"approval:{row.pk}:reminder:{today}",
        digest_note=f"{EventDelivery.REMINDED_BY_PREFIX}{reminder_name}",
    )


def _emit_instructor_review_explainer(offering: "ClassOffering", row: "ClassApproval") -> None:
    """Email the instructor that their class is in review (email-only, no bell row).

    Routes the preserved ``review_submitted_instructor.{txt,html}`` shell through the
    spine as the ``class_review_requested`` EMAIL channel, addressed to the instructor's
    ``primary_email`` via ``email_to``. ``recipient_user_ids=set()`` empties the
    resolver fan-out entirely: with a ``None`` guild the event's composed resolver
    returns the CLASS_APPROVER capability holders, and before this guard they each got
    a bell row, push, and Discord DM rendered from the generic copy ("Hi [missing:
    member_name]") carrying the instructor's edit link. The email's audit label is the
    event key (``class_review_requested``), and its ``email:<instructor>`` dedup ref
    keeps it independent of the reviewer email. No-op without an instructor email.
    """
    # Every listed instructor at their own address (#686); nobody with one, nothing sent.
    instructor_addresses = [member.primary_email for member in offering.instructor_list if member.primary_email]
    if not instructor_addresses:
        return
    from core.events.senders import emit_with_email_shell

    instructor_url = _absolute_url(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk}))
    template_context = {
        "offering": offering,
        "approvals": [row],
        "instructor_url": instructor_url,
    }
    emit_with_email_shell(
        "class_review_requested",
        target=offering,
        context={"guild": None},
        subject=f"Your class '{offering.title}' is in review",
        text_template="classes/emails/review_submitted_instructor.txt",
        html_template="classes/emails/review_submitted_instructor.html",
        template_context=template_context,
        url=instructor_url,
        email_to=instructor_addresses,
        period=f"approval:{row.pk}:instructor_explainer",
        recipient_user_ids=set(),
    )


def send_guild_lead_review_request(offering: "ClassOffering", approval: "ClassApproval") -> None:
    """Review request to the guild's lead and Class Reviewers + the instructor explainer.

    Fired from ``ClassOffering._notify_reviewer`` when the class's one gate is the Guild
    Lead, whose approval publishes it (#1183). One ``class_review_requested`` event sends the dedicated review email
    and the in-app row to the category's guild lead and the staff marked Class Reviewer
    (#816; plain staff are not asked, nor the class's own instructors unless one is the
    lead), each person's Email switch deciding the email; a second event sends the
    instructor explainer (email only).
    """
    guild = offering.category.guild if offering.category_id else None
    instructor_name = offering.staff_instructor_names or "An instructor"
    _emit_review_request(offering, approval, role_label="Guild Lead", guild=guild, instructor_name=instructor_name)
    _emit_instructor_review_explainer(offering, approval)


def send_admin_review_request(offering: "ClassOffering", approval: "ClassApproval") -> None:
    """Review request for lead-less categories: notify the CMS Administrators.

    Used when a category has no guild lead, so the CMS Administrator gate is the class's
    one review.
    The review email + in-app row ride the ``class_review_requested`` resolver — with a
    ``None`` guild it composes to the CMS Administrators (holders only) instead of
    blasting a static admin address list. The instructor still gets the explainer.

    A class with no guild is also every guild's to take (#1804): the lead and Class Reviewers
    of every guild (:meth:`ClassOffering.guildless_reviewer_user_ids`) get the request with
    copy saying approving adds it to their guild. A CMS Administrator who also reviews a
    guild gets that one only, so nobody gets two.
    """
    from core.events.resolvers import class_approvers

    instructor_name = offering.staff_instructor_names or "An instructor"
    if not offering.is_guildless:
        _emit_review_request(offering, approval, role_label="Admin", guild=None, instructor_name=instructor_name)
    else:
        reviewer_ids = offering.guildless_reviewer_user_ids()
        approver_ids = {user.pk for user, _reason in class_approvers({"guild": None})}
        _emit_review_request(
            offering,
            approval,
            role_label="Admin",
            guild=None,
            instructor_name=instructor_name,
            recipient_user_ids=approver_ids - reviewer_ids,
        )
        _emit_review_request(
            offering,
            approval,
            role_label="Guild Lead or Class Reviewer",
            guild=None,
            instructor_name=instructor_name,
            period=f"approval:{approval.pk}:guildless_request",
            recipient_user_ids=reviewer_ids,
            guildless=True,
        )
    _emit_instructor_review_explainer(offering, approval)


def send_class_review_decision(offering: "ClassOffering", row: "ClassApproval") -> None:
    """Emit the instructor's review-decision notice when any reviewer decides.

    One event per call carries the rich, outcome-specific decision email (preserved
    ``review_decision.{txt,html}`` shell) to the instructor via ``email_to`` plus — on
    the two outcomes that pinged the instructor's bell before — the matching in-app row.
    This collapses the old dedicated email + the model's ``instructor_class_approved`` /
    ``instructor_changes_requested`` ``dispatch`` into a single path, so an opted-in
    instructor gets exactly one email and one bell row, never two emails.

    Subject lines vary by outcome so the instructor's inbox tells the story:
      * "Your class is live!" on any approval, the guild lead's or an admin's, since one
        approval publishes (#1183) (email + ``instructor_class_approved`` bell).
      * "Changes requested" with reviewer notes verbatim (email + ``instructor_changes_requested`` bell).
      * "Declined" with reviewer notes (email only — no bell row before).
    """
    from classes.models import ClassApproval
    from core.events.senders import emit_with_email_shell

    # Every listed instructor (#686): one email each at their own address, and the bell row
    # through the resolver for the two outcomes that ring it. Nobody with an address, nothing sent.
    instructors = offering.instructor_list
    addresses = [member.primary_email for member in instructors if member.primary_email]
    if not addresses:
        return

    # An approval always publishes (#1183): ``decide`` refuses an unready class before the
    # row is saved, and the lifecycle hook publishes on any APPROVED row.
    fully_approved = row.decision == ClassApproval.Decision.APPROVED
    # event_key drives the instructor's bell row; (in_app_title, in_app_body) empty means
    # email-only (the resolver still finds the instructor, but emit creates no blank row).
    # ``resolver_instructor`` is the instructor only when a bell row is wanted, else None
    # so the resolver finds nobody and no in-app row is created.
    if fully_approved:
        subject = f"Your class '{offering.title}' is live!"
        public_url = offering.public_url
        edit_url = public_url
        event_key = "instructor_class_approved"
        in_app_title, in_app_body, in_app_url = "Your class was approved", offering.title, offering.public_path
        resolver_instructors: "list[Member]" = instructors
    elif row.decision == ClassApproval.Decision.CHANGES_REQUESTED:
        subject = f"Changes requested on '{offering.title}'"
        edit_url = _absolute_url(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk}))
        public_url = ""
        event_key = "instructor_changes_requested"
        in_app_title, in_app_body, in_app_url = (
            "Changes requested on your class",
            offering.title,
            offering.public_path,
        )
        resolver_instructors = instructors
    else:  # DENIED
        subject = f"Your class submission was declined: '{offering.title}'"
        edit_url = _absolute_url(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk}))
        public_url = ""
        event_key = "instructor_changes_requested"
        in_app_title, in_app_body, in_app_url = "", "", edit_url
        resolver_instructors = []

    template_context = {
        "offering": offering,
        "approval": row,
        "edit_url": edit_url,
        "public_url": public_url,
        "fully_approved": fully_approved,
    }
    emit_with_email_shell(
        event_key,
        target=offering,
        context={"instructors": resolver_instructors},
        subject=subject,
        text_template="classes/emails/review_decision.txt",
        html_template="classes/emails/review_decision.html",
        template_context=template_context,
        in_app_title=in_app_title,
        in_app_body=in_app_body,
        url=in_app_url,
        email_to=addresses,
        period=f"approval:{row.pk}:decision",
    )


def send_waitlist_joined_confirmation(registration: "Registration") -> None:
    """Confirm to a registrant that they're on the waitlist + their position.

    Fires on the WAITLISTED-creating branch of the register view (sold-out
    class + waitlist intent). Tells them what position they're in and what
    happens if a spot opens.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    self_serve_url = _absolute_url(reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}))
    class_url = offering.public_url
    template_context = {
        "registration": registration,
        "offering": offering,
        "position": registration.waitlist_position,
        "self_serve_url": self_serve_url,
        "class_url": class_url,
    }
    emit_with_email_shell(
        "waitlist_confirmed",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"You're on the waitlist for {offering.title}",
        text_template="classes/emails/waitlist_joined.txt",
        html_template="classes/emails/waitlist_joined.html",
        template_context=template_context,
        in_app_title="Added to the waitlist",
        in_app_body=offering.title,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        period=f"reg:{registration.pk}:waitlist_joined",
    )


def send_waitlist_spot_opened(registration: "Registration") -> None:
    """Emit the waitlist-spot-opened notice: claim email + one in-app row.

    Fires from ``ClassOffering.promote_next_from_waitlist`` after a confirmed
    registration cancels or refunds. One ``waitlist_spot_available`` event replaces the
    old dedicated send + the model's in-app ``dispatch``: the preserved claim email
    (lands on the registration page, claim-window link) goes to ``registration.email``
    via ``email_to``, while the ``next_waitlisted`` resolver posts the in-app row to the
    promoted member — same recipients, one path, no second email or duplicate bell row.
    """
    from classes.models import ClassSettings
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    register_url = _absolute_url(offering.register_path + f"?waitlist_token={registration.self_serve_token}")
    class_url = offering.public_url
    settings_obj = ClassSettings.load()
    template_context = {
        "registration": registration,
        "offering": offering,
        "register_url": register_url,
        "class_url": class_url,
        "claim_window_hours": settings_obj.waitlist_claim_window_hours,
    }
    emit_with_email_shell(
        "waitlist_spot_available",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"A spot opened in {offering.title}!",
        text_template="classes/emails/waitlist_spot_opened.txt",
        html_template="classes/emails/waitlist_spot_opened.html",
        template_context=template_context,
        in_app_title="A waitlist spot opened up",
        in_app_body=offering.title,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        period=f"reg:{registration.pk}:waitlist_spot_opened",
    )


def _promoted_template_context(registration: "Registration") -> dict[str, object]:
    """Shared template context for the two promoted-from-waitlist emails."""
    offering = registration.class_offering
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    return {
        "registration": registration,
        "offering": offering,
        "upcoming_sessions": upcoming_sessions,
        "class_url": offering.public_url,
        "self_serve_url": _absolute_url(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ),
        "pay_url": _absolute_url(
            reverse("classes:my_registration_pay", kwargs={"token": registration.self_serve_token})
        ),
        "amount_due_dollars": f"{registration.balance_due_cents / 100:.2f}",
        "gift": registration.gift_or_none,
    }


def send_waitlist_promoted(registration: "Registration") -> None:
    """Emit the plain "You're in" notice after a staff promote (no payment link).

    Sent for free promotes (computed due of 0) and when staff picks "Not now" on
    the pay-link follow-up. The ``reg:{pk}:promoted`` period delivers it once
    ever — the modal-close fallback can never stack a second copy.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    template_context = _promoted_template_context(registration)
    emit_with_email_shell(
        "waitlist_promoted",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"You're in! {offering.title}",
        text_template="classes/emails/promoted.txt",
        html_template="classes/emails/promoted.html",
        template_context=template_context,
        in_app_title="You're in the class",
        in_app_body=offering.title,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        period=f"reg:{registration.pk}:promoted",
    )


def send_payment_link_email(registration: "Registration", actor: "User | None") -> None:
    """Send (or deliberately re-send) the "You're in! Complete your payment" email.

    Emits the ``waitlist_promoted_pay`` event with the pay-page CTA, stamps
    ``payment_link_sent_at``, and logs PAYMENT_LINK_SENT attributed to ``actor``.
    The minute-bucketed period collapses a double-click into one delivery while a
    deliberate re-send in a later minute delivers again.

    Raises:
        RegistrationStateError: If the registration has no outstanding balance.
    """
    from classes import activity
    from classes.exceptions import RegistrationStateError
    from classes.models import CmsActivity
    from core.events.senders import emit_with_email_shell

    if not registration.is_unpaid:
        raise RegistrationStateError("This registration has no outstanding balance.")
    offering = registration.class_offering
    template_context = _promoted_template_context(registration)
    now = timezone.now()
    # A gift's money is owed by its buyer, so the link goes to them, worded for them (#1490 part 6).
    gift = registration.gift_or_none
    payer = registration.payer_member
    emit_with_email_shell(
        "waitlist_promoted_pay",
        actor=payer.user if payer is not None else None,
        target=registration,
        context={"member": payer},
        subject=(
            f"Finish paying for {registration.full_name}'s seat in {offering.title}"
            if gift is not None
            else f"You're in! Complete your payment for {offering.title}"
        ),
        text_template="classes/emails/promoted_pay.txt",
        html_template="classes/emails/promoted_pay.html",
        template_context=template_context,
        in_app_title="You're in — complete your payment",
        in_app_body=offering.title,
        # A gift's buyer is sent to pay, never to the recipient's page, which can cancel their seat.
        url=reverse(
            "classes:my_registration_pay" if gift is not None else "classes:my_registration",
            kwargs={"token": registration.self_serve_token},
        ),
        email_to=registration.payer_email,
        period=f"reg:{registration.pk}:paylink:{now:%Y%m%d%H%M}",
    )
    registration.payment_link_sent_at = now
    registration.save(update_fields=["payment_link_sent_at"])
    activity.log(
        CmsActivity.Kind.PAYMENT_LINK_SENT,
        class_offering=offering,
        registration=registration,
        actor=actor,
    )


def send_removal_notice(registration: "Registration", *, was_waitlisted: bool) -> None:
    """Emit the staff-removal notice — seat-holder and waitlist variants, one template pair.

    Called only from ``Registration.remove_by_staff`` so self-serve cancels and
    refund flows keep their current email behavior. The waitlist variant carries
    no seat, cancellation-of-a-confirmed-spot, or refund language — none of it is
    true for someone who never held a seat.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    if was_waitlisted:
        subject = f"You've been removed from the waitlist for {offering.title}"
        in_app_title = "Removed from a waitlist"
    else:
        subject = f"Your registration for {offering.title} was cancelled"
        in_app_title = "Your registration was cancelled"
    template_context = {
        "registration": registration,
        "offering": offering,
        "was_waitlisted": was_waitlisted,
        # A gift's recipient paid nothing, so is told of no payment or refund; the buyer's refund receipt says it (#1490 part 6).
        "show_refund_note": not was_waitlisted
        and registration.amount_paid_cents > 0
        and not registration.paid_by_someone_else,
        "amount_paid_dollars": f"{registration.amount_paid_cents / 100:.2f}",
        "class_url": offering.public_url,
        "browse_url": _absolute_url(reverse("classes:public_list")),
    }
    emit_with_email_shell(
        "registration_removed",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=subject,
        text_template="classes/emails/removed.txt",
        html_template="classes/emails/removed.html",
        template_context=template_context,
        in_app_title=in_app_title,
        in_app_body=offering.title,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        period=f"reg:{registration.pk}:removed",
    )


def send_registration_moved(registration: "Registration", *, source: "ClassOffering") -> None:
    """Tell a registrant that staff reassigned them from one class to another.

    Fired from :meth:`Registration.move_to`, the single move path both the teaching
    portal and the admin registrations tab go through. Nobody asked for this move, and
    the confirmation they are holding now names the wrong class, so the email leads with
    both classes by name and carries the new schedule plus a link to the new class page.

    Payment is deliberately not mentioned: ``move_to`` reconciles no money (a $60 seat
    moved into a $45 class stays paid at $60), so any figure here would be a promise the
    system does not keep. Staff settle the difference by hand and say so themselves.

    Args:
        registration: The moved registration, already pointing at its new class.
        source: The class it came FROM — read before the move, since the row no
            longer references it.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    upcoming_sessions = list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at"))
    template_context = {
        "registration": registration,
        "offering": offering,
        "source": source,
        "upcoming_sessions": upcoming_sessions,
        "class_url": offering.public_url,
        "self_serve_url": _absolute_url(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ),
        "is_waitlisted": registration.status == registration.Status.WAITLISTED,
    }
    emit_with_email_shell(
        "registration_moved",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        context={"member": registration.member},
        subject=f"You've been moved to {offering.title}",
        text_template="classes/emails/moved.txt",
        html_template="classes/emails/moved.html",
        template_context=template_context,
        in_app_title="You've been moved to another class",
        in_app_body=f"{source.title} to {offering.title}",
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        email_to=registration.email,
        # Each move is its own notice: a student moved twice hears about it twice, and
        # the pair of class pks makes the second move a different bucket from the first.
        period=f"reg:{registration.pk}:moved:{source.pk}:{offering.pk}",
    )


def send_new_dates(
    registration: "Registration", *, before: list[str], after: list[str], token: str, changed_by: str
) -> None:
    """Tell one registrant their live class has new dates: old and new, the class page, their registration (#1186).

    Sent by :func:`classes.tasks.send_new_dates_notices` after the class's instructor saved a
    date change. To ``registration.email``, so a guest with no account hears too. ``token``
    names this change: the same change never emails a registrant twice, a later one does.

    Args:
        registration: A seat holding registration on the class.
        before: The class's dates before the save (:attr:`ClassOffering.date_lines`).
        after: Its dates now.
        token: The change's own id, minted by :meth:`ClassOffering.announce_new_dates`.
        changed_by: Who the email says changed the dates: the class's instructors when one of
            them did, else Past Lives (#1740). The task reads it once for every registrant.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    self_serve_path = reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    template_context = {
        "registration": registration,
        "offering": offering,
        "before": before,
        "after": after,
        "class_url": offering.public_url,
        "self_serve_url": _absolute_url(self_serve_path),
        "is_waitlisted": registration.status == registration.Status.WAITLISTED,
        "refund_on_cancel": registration.took_payment and registration.status != registration.Status.WAITLISTED,
        "refund_to_gifter": registration.paid_by_someone_else,
        "gift": registration.gift_or_none,
        "changed_by": changed_by,
        "photo_url": _absolute_photo_url(offering.card_photo_url),
    }
    emit_with_email_shell(
        "class_rescheduled",
        actor=None,
        target=registration,
        context={"member": registration.member},
        subject=f"{offering.title} has new dates",
        text_template="classes/emails/new_dates.txt",
        html_template="classes/emails/new_dates.html",
        template_context=template_context,
        in_app_title="Your class has new dates",
        in_app_body=offering.title,
        url=self_serve_path,
        email_to=registration.email,
        period=f"reg:{registration.pk}:new_dates:{token}",
    )


def send_new_dates_lead_notice(
    offering: "ClassOffering", *, before: list[str], after: list[str], actor_id: int | None, token: str
) -> None:
    """Tell the guild lead (the CMS Administrators for a class with no lead) that a live class moved (#1186).

    A notice, nothing to decide: the class stays live. Whoever made the change is left out, so a
    lead moving their own class is not told what they just did.
    """
    from core.events import resolvers
    from core.events.emit import emit
    from core.events.registry import CLASS_RESCHEDULED_LEAD_NOTICE, get_event

    guild = offering.new_dates_guild
    context = {
        "guild": guild,
        "instructor_name": offering.instructor_names or "The instructor",
        "class_title": offering.title,
        "old_dates": "; ".join(before),
        "new_dates": "; ".join(after),
        "class_url": _absolute_url(reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})),
    }
    audience = resolvers.resolve(get_event(CLASS_RESCHEDULED_LEAD_NOTICE).recipient, context)
    emit(
        CLASS_RESCHEDULED_LEAD_NOTICE,
        target=offering,
        context=context,
        url=reverse("classes:teach_class_detail", kwargs={"pk": offering.pk}),
        recipient_user_ids={user.pk for user, _reason in audience if user.pk != actor_id},
        period=f"offering:{offering.pk}:new_dates:{token}",
    )


def send_duplicate_payment_alert(
    registration: "Registration", *, amount_cents: int, payment_intent: str, session_id: str
) -> None:
    """Alert the admins that a balance payment landed AFTER the row was already settled.

    The studio has collected twice and a refund is owed, so silence is unacceptable: the
    ``classes.duplicate_payment_alert`` event forces its email to every Admin
    (``fog_admins``), whatever their switches say. Flat-text body wrapped in the branded
    shell. The period is keyed on this payment, so a second duplicate the same day is a
    new alert, never swallowed as a repeat of the first.
    """
    from core.events.senders import emit_flat_email

    offering = registration.class_offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    stripe_url = f"https://dashboard.stripe.com/payments/{payment_intent}"
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    body = (
        f"{name} ({registration.email}) paid ${amount_cents / 100:.2f} online for "
        f'"{offering.title}" AFTER the balance was already settled (marked paid by staff, '
        f"or an earlier payment landed first).\n\n"
        f"A refund is owed for one of the two payments.\n\n"
        f"Registration: {detail_url}\n"
        f"Stripe payment: {stripe_url}\n"
        f"Checkout session: {session_id}"
    )
    emit_flat_email(
        "classes.duplicate_payment_alert",
        target=registration,
        subject=f"Duplicate payment: {name}, {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration.pk}:payment:{payment_intent or session_id}",
    )


def send_registration_resume_link(registration: "Registration") -> None:
    """Email the self-serve link for a signup a stranger's browser asked to pick up.

    The register form takes an email address and believes nobody: anyone can type
    anyone's. So when a browser we cannot tie to this registration asks to resume it,
    the link goes to the address on file and nowhere else, and the page that asked is
    told nothing. Knowing a person's email is then not enough to reach their booking,
    cancel it, or move its checkout.

    Modelled on the find-your-account email (``core.find_account``): flat text, safe to
    ignore, and deliberately not a preference-controlled notification — this is how a
    legitimate registrant on a new device or a fresh browser gets back into a signup
    they have not finished, so muting class notices must not silence it.
    """
    self_serve_url = _absolute_url(reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}))
    offering = registration.class_offering
    class_url = offering.public_url
    name = registration.first_name.strip()
    greeting = f"Hi {name}," if name else "Hi,"
    body = (
        f"{greeting}\n\n"
        f'Somebody just started signing up for "{offering.title}" with this email address. '
        f"You already have a signup for that class, so here is the link to it:\n\n"
        f"{self_serve_url}\n\n"
        f"That link opens your registration, where you can finish paying if you still owe "
        f"anything, or cancel it.\n\n"
        f"Class details: {class_url}\n\n"
        f"If this wasn't you, nothing has changed and you can ignore this email. Your "
        f"registration is only reachable through the link above."
    )
    core_email.send(
        to=registration.email,
        subject=f"Your signup for {offering.title}",
        trigger_kind="classes.registration_resume_link",
        text_body=body,
        html_body=_flat_text_email_html(body),
    )


def send_orphaned_payment_alert(
    registration: "Registration", *, amount_cents: int, payment_intent: str, session_id: str
) -> None:
    """Alert the admins that a payment landed on a registration that can no longer take the seat.

    The registrant cancelled (or was refunded) and the class seat has since gone to a
    live signup for the same person, so confirming this row back in is not possible.
    The card has been charged and nothing else in the app points at that charge, so a
    human has to decide between a refund and a manual re-seat. The
    ``classes.orphaned_payment_alert`` event forces its email to every Admin
    (``fog_admins``). Flat-text body wrapped in the branded shell; the period is keyed on
    this payment, like the duplicate alert.
    """
    from classes.models import SELF_CANCEL_REASON
    from core.events.senders import emit_flat_email

    offering = registration.class_offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    stripe_url = f"https://dashboard.stripe.com/payments/{payment_intent}"
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    if registration.status == registration.Status.CANCELLED and registration.cancellation_reason == SELF_CANCEL_REASON:
        why = (
            "They cancelled this signup themselves before paying, and any credit or gift code it held went "
            "back, so this payment bought no seat."
        )
    elif registration.status == registration.Status.PENDING:
        why = (
            "They had changed to another price option, and the option this payment was for has no room left, so it "
            "bought no seat. They may still pay for the option they changed to."
        )
    elif not offering.live_registration_for_email(registration.email):
        why = (
            "The signup was let go before this payment landed, and the class has no room left for the price option "
            "it was for, so it bought no seat."
        )
    else:
        why = "That seat already belongs to another live signup for the same person, so this payment could not be applied."
    body = (
        f"{name} ({registration.email}) paid ${amount_cents / 100:.2f} online for "
        f'"{offering.title}" through a checkout page that was left open on a registration '
        f"which is now {registration.get_status_display().lower()}.\n\n"
        f"{why} Either refund it or re-seat them by hand.\n\n"
        f"Registration: {detail_url}\n"
        f"Stripe payment: {stripe_url}\n"
        f"Checkout session: {session_id}"
    )
    emit_flat_email(
        "classes.orphaned_payment_alert",
        target=registration,
        subject=f"Payment needs a decision: {name}, {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration.pk}:payment:{payment_intent or session_id}",
    )


def send_unmatched_class_payment_alert(session: dict[str, Any], *, registration_id: str) -> None:
    """Alert the admins that a class Checkout was paid for a signup that no longer exists.

    Back from Stripe deletes an unpaid signup, and an admin can delete one by hand; a tab left open
    on that Checkout can still be paid. The money then has no row to land on, so the
    ``classes.orphaned_payment_alert`` event forces this email to every Admin, keyed on the payment.
    """
    from core.events.senders import emit_flat_email

    metadata = session.get("metadata") or {}
    payment_intent = session.get("payment_intent") or ""
    amount_total = session.get("amount_total")
    amount = f"${amount_total / 100:.2f}" if isinstance(amount_total, int) else "an unknown amount"
    stripe_url = (
        f"https://dashboard.stripe.com/payments/{payment_intent}"
        if payment_intent
        else "https://dashboard.stripe.com/payments"
    )
    email = session.get("customer_email") or (session.get("customer_details") or {}).get("email") or "unknown"
    body = (
        f'Someone ({email}) paid {amount} online for the class "{metadata.get("class_slug", "")}" '
        f"on signup #{registration_id}, which no longer exists: it was let go before the payment landed.\n\n"
        f"This payment bought no seat. Either refund it or seat them by hand.\n\n"
        f"Stripe payment: {stripe_url}\n"
        f"Checkout session: {session.get('id', '')}"
    )
    emit_flat_email(
        "classes.orphaned_payment_alert",
        subject=f"Payment needs a decision: signup #{registration_id} no longer exists",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration_id}:payment:{payment_intent or session.get('id', '')}",
    )


def send_credit_short_alert(
    registration: "Registration", *, owed_cents: int, planned_cents: int, payment_intent: str, session_id: str
) -> None:
    """Alert the Billing Administrators that a paid class checkout could not take back the credit it planned.

    The card paid its part after the signup's credit or gift code hold was released, and the balance
    no longer holds what the checkout planned, so the seat is confirmed with money still owed. The
    ``classes.billing_review_alert`` event forces this email to every Billing Administrator, keyed on
    the payment.
    """
    from core.events.senders import emit_flat_email

    offering = registration.class_offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    body = (
        f'{name} ({registration.email}) paid by card for "{offering.title}" with a checkout that planned '
        f"${planned_cents / 100:.2f} of credit or gift code for the rest. That hold had been released before the "
        f"payment landed, and only ${(planned_cents - owed_cents) / 100:.2f} of it was still there.\n\n"
        f"The seat is confirmed with ${owed_cents / 100:.2f} still owed. Send a payment link from the roster, "
        f"or refund the payment.\n\n"
        f"Registration: {detail_url}\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{payment_intent}\n"
        f"Checkout session: {session_id}"
    )
    emit_flat_email(
        "classes.billing_review_alert",
        target=registration,
        subject=f"Class payment short of its credit: {name}, {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration.pk}:credit-short:{payment_intent or session_id}",
    )


def send_refund_split_alert(
    registrations: "Sequence[Registration]", *, payment_intent: str, stripe_refund_id: str, amount_cents: int
) -> None:
    """Alert the Billing Administrators that a Stripe dashboard refund could not be split across an order's seats.

    One payment paid for several seats (#1671). A refund made in the Stripe dashboard names the payment,
    not a seat, so the app splits it by what each seat can still refund. When the seats hold less than
    the refund, guessing would mark the wrong people refunded, so nothing is recorded and a person
    decides. Forced to every Billing Administrator through ``classes.billing_review_alert``.
    """
    from core.events.senders import emit_flat_email

    offering = registrations[0].class_offering
    lines = "\n".join(
        f"- {(f'{r.first_name} {r.last_name}'.strip() or r.email)}: "
        + _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": r.pk}))
        for r in registrations
    )
    body = (
        f"A refund of ${amount_cents / 100:.2f} was made in the Stripe dashboard on a payment for {len(registrations)} "
        f'seats in "{offering.title}". The seats hold less than that to refund, so it could not be split between '
        f"them and the app recorded none of it.\n\n"
        f"Decide which seats it was for and settle them by hand.\n\n"
        f"{lines}\n\n"
        f"Stripe payment: https://dashboard.stripe.com/payments/{payment_intent}\n"
        f"Stripe refund: {stripe_refund_id}"
    )
    emit_flat_email(
        "classes.billing_review_alert",
        subject=f"Refund needs a decision: {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"refund-split:{stripe_refund_id}",
    )


def send_eventbrite_oversold_alert(registration: "Registration") -> None:
    """Alert the Admins that an Eventbrite ticket landed on a class that was already full.

    The buyer has paid, so the seat was created anyway and the class is now over capacity: a
    person has to make room or refund the ticket in Eventbrite. Rides the forced
    ``classes.orphaned_payment_alert`` event (a payment that needs a decision), so every Admin
    gets it whatever their switches say. The period is keyed on the ticket.
    """
    from core.events.senders import emit_flat_email

    offering = registration.class_offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    name = f"{registration.first_name} {registration.last_name}".strip() or registration.email
    body = (
        f'{name} ({registration.email}) bought a ticket on Eventbrite for "{offering.title}", '
        f"which was already full. They have paid, so they are registered, and the class is now "
        f"{offering.seats_taken} of {offering.capacity}.\n\n"
        f"Make room for them, or refund the ticket in Eventbrite.\n\n"
        f"Registration: {detail_url}\n"
        f"Eventbrite order: {registration.eventbrite_order_id}"
    )
    emit_flat_email(
        "classes.orphaned_payment_alert",
        target=registration,
        subject=f"Oversold on Eventbrite: {name}, {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration.pk}:eventbrite:{registration.eventbrite_attendee_id}",
    )


def send_eventbrite_shared_email_alert(registration: "Registration", email: str) -> None:
    """Alert the Admins that an Eventbrite ticket was seated under a seat alias of ``email``.

    plfog holds one seat per address per class, and Eventbrite copies the buyer's address onto
    every ticket unless it asks per ticket. The buyer has paid, so the ticket is seated as
    ``local+seatN@domain``; a person should find out who is actually coming. Rides the same
    forced event as the oversold alert, keyed on the ticket.
    """
    from core.events.senders import emit_flat_email

    offering = registration.class_offering
    detail_url = _absolute_url(reverse("classes:admin_registration_detail", kwargs={"pk": registration.pk}))
    name = f"{registration.first_name} {registration.last_name}".strip() or email
    body = (
        f'{name} bought a ticket on Eventbrite for "{offering.title}" under {email}, which '
        f"already holds a seat in this class. They have paid, so they are registered as "
        f"{registration.email}.\n\n"
        f"Ask the buyer who is coming on that ticket, and update the name and email.\n\n"
        f"Registration: {detail_url}\n"
        f"Eventbrite order: {registration.eventbrite_order_id}"
    )
    emit_flat_email(
        "classes.orphaned_payment_alert",
        target=registration,
        subject=f"Eventbrite ticket on a shared email: {name}, {offering.title}",
        text_body=body,
        html_body=_flat_text_email_html(body),
        period=f"reg:{registration.pk}:eventbrite-shared:{registration.eventbrite_attendee_id}",
    )


def send_eventbrite_listing_down_alert(offering: ClassOffering) -> None:
    """Tell the Webmasters that a class plfog published on Eventbrite reads as a draft or deleted there now (#1438).

    Rides ``automation.failed``, the Webmasters' alert, as the daily Eventbrite check found it:
    bell and push first, then the email, the two passes :func:`core.scheduled_jobs.alert_webmasters`
    uses so a failing email never costs the bell. The caller alerts only on a change of status,
    so this goes once per takedown or deletion; the period (the class, its status and the Pacific day) keeps a retry the
    same day from repeating it. Raises when an emit raises, so the caller keeps the old status
    and tries again on the next read.
    """
    from core.events.channels import Message
    from core.events.emit import emit
    from core.events.registry import AUTOMATION_FAILED, Channel

    path = reverse("classes:teach_class_eventbrite", kwargs={"pk": offering.pk})
    link = _absolute_url(path)
    title = f"{offering.title} is no longer live on Eventbrite"
    if offering.eventbrite_status == offering.EventbriteEventStatus.DELETED:
        what = "Eventbrite no longer has this class's listing, so nobody can buy a ticket there. It was deleted on Eventbrite."
    else:
        what = (
            "Eventbrite shows this class's listing as a draft, so nobody can buy a ticket there. "
            "plfog had published it, so it was unpublished or taken down on Eventbrite."
        )
    body = f"{what} plfog never publishes it again."
    email = Message(
        title=title, body=f"{body}\n\nSee the class's Eventbrite tab: {link}", url=link, trigger_kind=AUTOMATION_FAILED
    )
    period = f"{AUTOMATION_FAILED}:eventbrite-down:{offering.pk}:{offering.eventbrite_status}:{timezone.localdate():%Y-%m-%d}"
    for suppress_email, suppress_push in ((True, False), (False, True)):
        emit(
            AUTOMATION_FAILED,
            context={},
            target=offering,
            title=title,
            body=body,
            url=path,
            period=period,
            messages={Channel.EMAIL: email},
            suppress_email=suppress_email,
            suppress_push=suppress_push,
        )


def eventbrite_rules_failed_email(offering: "ClassOffering", problems: "Sequence[object]") -> tuple[str, str]:
    """The subject and body of :func:`send_eventbrite_rules_failed`; the email gallery renders it too.

    Args:
        offering: The live class that was not listed.
        problems: The listing check's problems, each read as its line (``ListingFinding``).
    """
    edit_url = _absolute_url(reverse("classes:teach_class_edit", kwargs={"pk": offering.pk}))
    lines = "\n".join(f"- {problem}" for problem in problems)
    body = (
        f'"{offering.title}" is live on Past Lives, but it was not listed on Eventbrite. Eventbrite '
        f"takes down listings that break its selling rules, so nothing was sent.\n\n"
        f"Fix these:\n{lines}\n\n"
        f"You can fix them yourself on the class's edit page, dates included: {edit_url}\n\n"
        f"Once the change is saved, the class lists on Eventbrite on its own."
    )
    return f'"{offering.title}" was not listed on Eventbrite', body


def send_eventbrite_rules_failed(offering: "ClassOffering") -> None:
    """Tell the instructor their live class was not listed on Eventbrite, and what to fix (#725).

    Sent by :meth:`ClassOffering.sync_eventbrite_listing` when a class with Submit to Eventbrite
    ticked fails the listing check as it goes out, so nothing reached Eventbrite. A live class is
    fixed on its edit page, its dates included (#1186); once the change is saved, the class lists
    on its own. Flat text, like the other operational class notices; a class with no instructor
    email sends nothing.
    """
    addresses = [member.primary_email for member in offering.instructor_list if member.primary_email]
    if not addresses:
        return
    subject, body = eventbrite_rules_failed_email(offering, offering.eventbrite_listing_check().problems)
    core_email.send(
        to=addresses,
        subject=subject,
        trigger_kind="classes.eventbrite_rules_failed",
        text_body=body,
        html_body=_flat_text_email_html(body),
        best_effort=True,
    )


def eventbrite_finish_subject(offering: "ClassOffering") -> str:
    """The finish email's subject; the retry also reads it back off the email log to count failures."""
    return f"Finish registering for {offering.title}"


def send_eventbrite_finish_registration(
    registration: "Registration", *, to: str, offers_account: bool, has_questions: bool
) -> None:
    """Email an Eventbrite ticket's link to finish registering: waivers, questions, an account (#652).

    Eventbrite sends the receipt; this is the one email plfog sends a buyer. ``to`` is the
    buyer's own address, which differs from ``registration.email`` only on a ``+seatN``
    seat; that email says the link is for another seat and asks the buyer to pass it on.
    Transactional and addressed by ``email_to``, so nobody can mute it, and keyed on the
    registration so it goes once.
    """
    from core.events.senders import emit_with_email_shell

    offering = registration.class_offering
    finish_path = reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    emit_with_email_shell(
        "classes.eventbrite_finish_registration",
        target=registration,
        context={"member": None},
        subject=eventbrite_finish_subject(offering),
        text_template="classes/emails/eventbrite_finish.txt",
        html_template="classes/emails/eventbrite_finish.html",
        template_context={
            "registration": registration,
            "offering": offering,
            "upcoming_sessions": list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at")),
            "finish_url": _absolute_url(finish_path),
            "for_another_seat": to != registration.email,
            "has_questions": has_questions,
            "offers_account": offers_account,
        },
        email_to=to,
        period=f"reg:{registration.pk}:eventbrite-finish",
        recipient_user_ids=set(),
    )


def gifted_seat_subject(registration: "Registration") -> str:
    """The gifted email's subject; the finish retry also reads it back off the email log to count failures."""
    giver = registration.gifted_by
    who = giver.display_name if giver is not None else "Past Lives"
    return f"{who} gifted you a class: {registration.class_offering.title}"


def gifted_seat_context(registration: "Registration") -> dict[str, object]:
    """The gifted email's context: who gave it, the class, when, where, and the finish link. No price."""
    offering = registration.class_offering
    return {
        "registration": registration,
        "offering": offering,
        "giver": registration.gifted_by,
        # An instructor gifting their own class is not named twice ("Ana gave you a seat ... with Ana").
        "giver_teaches": registration.gifted_by is not None and offering.teaches(registration.gifted_by),
        "upcoming_sessions": list(offering.sessions.filter(starts_at__gte=timezone.now()).order_by("starts_at")),
        "photo_url": _absolute_photo_url(offering.card_photo_url),
        "finish_url": _absolute_url(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ),
        "class_url": offering.public_url,
    }


def send_gifted_seat_email(registration: "Registration", *, to: str) -> None:
    """Email a gifted seat's holder: the class is theirs, free, and the link to finish (#1703).

    The registration email without the payment parts: who gave it, when, where, what to bring,
    and Finish Your Registration, where they type their name, sign the waiver and answer the
    class's questions. Transactional, addressed by ``email_to``, keyed on the registration so a
    retry or a second run of the task sends it once.
    """
    from core.events.registry import CLASSES_GIFTED_SEAT
    from core.events.senders import emit_with_email_shell

    emit_with_email_shell(
        CLASSES_GIFTED_SEAT,
        target=registration,
        context={"member": None},
        subject=gifted_seat_subject(registration),
        text_template="classes/emails/gifted.txt",
        html_template="classes/emails/gifted.html",
        template_context=gifted_seat_context(registration),
        email_to=to,
        period=f"reg:{registration.pk}:gifted",
        recipient_user_ids=set(),
    )


def build_class_reminder_occurrence(
    registration: "Registration",
    session: "ClassSession",
    *,
    hours_before: int,
) -> "ScheduledOccurrence":
    """Build the scheduled ``class_reminder`` occurrence for one (registration, session).

    The generalized scheduler (:mod:`core.events.scheduler`) walks these: the
    occurrence's timing is ``session.starts_at − hours_before`` and its dedupe
    ``period`` is ``reg:<pk>:reminder:<session_pk>`` — the SAME bucket the immediate
    send used, so the class reminder fires exactly once per (registration, session)
    via :class:`core.models.EventDelivery` alone (no separate
    ``RegistrationReminder`` row needed — design §2.5/§2.6).

    The reminder EMAIL stays a rich structural shell (``reminder.{txt,html}``),
    rendered into a per-channel ``Channel.EMAIL`` message so the body is byte-for-byte
    identical to today; the in-app row + push render from copy (``title``/``body``).
    """
    from datetime import timedelta

    from core.events.channels import Message
    from core.events.registry import Channel
    from core.events.scheduler import ScheduledOccurrence
    from core.events.senders import email_shell_message

    offering = session.class_offering
    self_serve_path = reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    self_serve_url = _absolute_url(self_serve_path)
    class_url = offering.public_url
    template_context = {
        "registration": registration,
        "session": session,
        "offering": offering,
        "self_serve_url": self_serve_url,
        "class_url": class_url,
    }
    email_message: Message = email_shell_message(
        event_key="class_reminder",
        subject=f"Reminder: {offering.title} — {timezone.localtime(session.starts_at):%a %b %-d at %-I:%M %p}",
        text_template="classes/emails/reminder.txt",
        html_template="classes/emails/reminder.html",
        template_context=template_context,
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
    )
    return ScheduledOccurrence(
        event_key="class_reminder",
        anchor=session.starts_at,
        offset=timedelta(hours=-hours_before),
        context={"member": registration.member},
        period=f"reg:{registration.pk}:reminder:{session.pk}",
        actor=registration.member.user if registration.member is not None else None,
        target=registration,
        title="Class reminder",
        body=f"{offering.title} starts soon.",
        url=reverse("classes:my_registration", kwargs={"token": registration.self_serve_token}),
        messages={Channel.EMAIL: email_message},
        email_to=registration.email,
    )
