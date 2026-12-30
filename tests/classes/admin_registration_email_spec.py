"""The Admins' new registration email puts the class's date, seats left and price up front (Morlock, 2026-12-29).

The old email was a wall of text built in Python: no class date, a capacity of "6/6" that never said full, a
minimum still shown once met, and a class link that was not a link. The email is now a template with a subject
that leads with the facts, a hidden preview line, labeled rows and two buttons.
"""

from __future__ import annotations

import datetime
import re
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.core import mail
from django.urls import reverse
from django.utils import timezone

from classes.emails import admin_registration_context, send_admin_registration_notification
from classes.factories import (
    ClassOfferingFactory,
    ClassSessionFactory,
    DiscountCodeFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassOffering, Registration, RegistrationAnswer, RegistrationQuestion
from membership.models import Member

pytestmark = pytest.mark.django_db

# A Saturday far enough ahead that every spec's class is still to come.
_STARTS = timezone.make_aware(datetime.datetime(2099, 1, 10, 18, 0))


def _admin(email: str = "admin@example.com") -> Member:
    member = UserFactory(username=email, email=email).member  # type: ignore[attr-defined]
    member.fog_role = Member.FogRole.ADMIN
    member.save(update_fields=["fog_role"])
    return member


def _class(
    *, capacity: int = 4, price_cents: int = 13900, title: str = "Intro to Block Printing", **kw: Any
) -> ClassOffering:
    offering = cast(
        "ClassOffering",
        ClassOfferingFactory(
            title=title, capacity=capacity, price_cents=price_cents, status=ClassOffering.Status.PUBLISHED, **kw
        ),
    )
    ClassSessionFactory(class_offering=offering, starts_at=_STARTS, ends_at=_STARTS + datetime.timedelta(hours=2))
    return offering


def _reg(offering: ClassOffering, **kw: Any) -> Registration:
    fields: dict[str, Any] = {
        "first_name": "Dana",
        "last_name": "Example",
        "email": "dana@example.com",
        "status": "confirmed",
        "amount_paid_cents": 12500,
    }
    fields.update(kw)
    return cast("Registration", RegistrationFactory(class_offering=offering, **fields))


def _sent() -> tuple[str, str, str]:
    """The one admin copy's (subject, text, html)."""
    (msg,) = [m for m in mail.outbox if m.to == ["admin@example.com"]]
    return msg.subject, msg.body, msg.alternatives[0][0]


def _send(registration: Registration) -> tuple[str, str, str]:
    _admin()
    send_admin_registration_notification(registration)
    return _sent()


def _hrefs(html: str) -> list[str]:
    return re.findall(r'<a [^>]*href="([^"]+)"', html)


def describe_the_subject():
    def it_leads_with_the_class_the_date_the_seats_left_and_the_price():
        offering = _class()
        _reg(offering, first_name="Sam", email="sam@example.com")
        subject, _, _ = _send(_reg(offering))
        assert subject == "New Registration! Intro to Block Printing · Sat Jan 10 · 2 of 4 left · $125"

    def it_says_full_when_the_last_seat_went():
        offering = _class(capacity=1)
        subject, _, _ = _send(_reg(offering))
        assert "· FULL ·" in subject
        assert "left" not in subject

    def it_says_free_for_a_free_seat():
        subject, _, _ = _send(_reg(_class(price_cents=0), amount_paid_cents=0))
        assert subject.endswith("· Free")

    def it_says_gift_for_a_seat_an_instructor_or_admin_gave():
        offering = _class()
        seat = offering.gift_seat("rosa@example.com", giver=_admin("giver@example.com"))
        subject, _, _ = _send(Registration.objects.get(pk=seat.pk))
        assert subject.endswith("· Gift")

    def it_counts_more_sessions_after_the_first_date():
        offering = _class()
        ClassSessionFactory(
            class_offering=offering,
            starts_at=_STARTS + datetime.timedelta(days=7),
            ends_at=_STARTS + datetime.timedelta(days=7, hours=2),
        )
        subject, _, _ = _send(_reg(offering))
        assert "· Sat Jan 10 +1 ·" in subject

    def it_still_names_the_class_and_price_when_it_has_no_dates_or_seat_cap():
        offering = cast(
            "ClassOffering",
            ClassOfferingFactory(
                title="Glass Fusing",
                price_cents=5000,
                status=ClassOffering.Status.PUBLISHED,
                scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE,
            ),
        )
        subject, _, _ = _send(_reg(offering, amount_paid_cents=5000))
        assert subject == "New Registration! Glass Fusing · Flexible · $50"

    def it_shortens_a_long_title_at_a_word():
        offering = _class(title="An Extremely Long Class Title About Letterpress And Bookbinding")
        context = admin_registration_context(_reg(offering))
        assert context["subject"].startswith("New Registration! An Extremely Long Class Title About… · Sat Jan 10")


def describe_the_preview_line():
    def it_names_who_booked_where_from_and_how_that_source_is_doing():
        offering = _class()
        tags = {"came_from_source": "instagram", "came_from_medium": "social", "came_from_campaign": ""}
        _reg(offering, first_name="Sam", email="sam@example.com", **tags)
        _, _, html = _send(_reg(offering, **tags))
        preheader = re.search(r"<div[^>]*data-preheader[^>]*>(.*?)</div>", html, re.DOTALL)
        assert preheader is not None
        assert "display:none" in preheader.group(0).replace(" ", "")
        assert "Dana booked via Past Lives Makerspace Instagram post · 2 sign-ups from that source so far" in (
            preheader.group(1)
        )
        # The padding keeps the preview from pulling in body text after it.
        assert "&#847;" in preheader.group(1)
        # It is the first thing in the body.
        body = html[html.index("<body") :]
        assert body.index("data-preheader") < body.index("Intro to Block Printing")

    def it_says_what_they_said_when_no_link_was_tracked():
        reg = _reg(_class())
        question, _ = RegistrationQuestion.objects.get_or_create(prompt="How did you hear about us?")
        RegistrationAnswer.objects.create(registration=reg, question=question, answer_text="A friend")
        assert admin_registration_context(reg)["preheader"] == "Dana booked · no tracked link · they said A friend"

    def it_falls_back_to_the_email_when_a_gifted_seat_has_no_name_yet():
        offering = _class()
        seat = offering.gift_seat("rosa@example.com", giver=_admin("giver@example.com"))
        preheader = admin_registration_context(Registration.objects.get(pk=seat.pk))["preheader"]
        assert preheader.startswith("rosa@example.com booked")


def describe_the_body():
    def it_shows_the_class_date_and_time_and_instructor():
        offering = _class()
        _, text, html = _send(_reg(offering))
        assert "Sat, Jan 10, 2099 at 6:00 PM to 8:00 PM" in html
        assert "Sat, Jan 10, 2099 at 6:00 PM to 8:00 PM" in text
        assert offering.staff_instructor_names in html
        assert f"with {offering.staff_instructor_names}" in text

    def it_says_how_many_seats_are_left_or_that_it_is_full():
        offering = _class(capacity=2)
        _, text, html = _send(_reg(offering))
        assert "1 of 2 left" in html
        assert "1 of 2 left" in text
        mail.outbox = []
        send_admin_registration_notification(_reg(offering, email="sam@example.com"))
        _, text, html = _sent()
        assert "FULL" in html
        assert "FULL" in text

    def it_says_how_many_more_the_minimum_needs_and_by_when():
        offering = _class(capacity=6, minimum_signups=3, registration_cutoff_hours=24)
        _, text, html = _send(_reg(offering))
        assert "Needs 2 more to run by Fri Jan 9" in html
        assert "Needs 2 more to run by Fri Jan 9" in text

    def it_drops_the_minimum_once_it_is_met():
        offering = _class(capacity=6, minimum_signups=2, registration_cutoff_hours=24)
        _reg(offering, email="sam@example.com")
        _, text, html = _send(_reg(offering))
        assert "to run" not in html
        assert "to run" not in text

    def it_shows_the_code_and_the_list_price_when_it_was_discounted():
        code = DiscountCodeFactory(code="MEMBER10", discount_pct=10)
        _, text, html = _send(_reg(_class(), discount_code=code))
        assert "<strong" in html and "$125.00</strong>" in html
        assert "code MEMBER10" in html
        assert "list price $139.00" in html
        assert "$125.00 · code MEMBER10 · list price $139.00" in text

    def it_shows_no_list_price_when_they_paid_it():
        _, text, _ = _send(_reg(_class(price_cents=12500)))
        assert "list price" not in text
        assert "Paid: $125.00\n" in text

    def it_counts_the_places_a_price_option_covers():
        reg = _reg(_class(), option_name="Two people", option_price_cents=25000, places=2, amount_paid_cents=25000)
        _, text, html = _send(reg)
        assert "Seats: 2 · Two people\n" in text
        assert "2 · Two people" in html
        assert "list price $250.00" not in text

    def it_tags_a_member_and_links_their_email():
        member = cast("Member", UserFactory(email="dana@example.com").member)  # type: ignore[attr-defined]
        member.status = Member.Status.ACTIVE
        member.save(update_fields=["status"])
        _, text, html = _send(_reg(_class(), member=member))
        assert "mailto:dana@example.com" in _hrefs(html)
        assert ">Member</span>" in html
        assert "Dana Example <dana@example.com> · Member" in text

    def it_tags_an_account_that_is_not_a_membership():
        member = cast("Member", UserFactory(email="dana@example.com").member)  # type: ignore[attr-defined]
        member.status = Member.Status.GUEST
        member.save(update_fields=["status"])
        _, text, _ = _send(_reg(_class(), member=member))
        assert "Dana Example <dana@example.com> · Has an account" in text

    def it_shows_the_order_number_and_the_newsletter_answer():
        reg = _reg(_class(), wants_newsletter=True)
        _, text, html = _send(reg)
        assert f"Order: {reg.order_number}\n" in text
        assert reg.order_number in html
        assert "Newsletter: Yes\n" in text

    def it_names_the_eventbrite_order_for_an_eventbrite_seat():
        reg = _reg(_class(), source=Registration.Source.EVENTBRITE, eventbrite_order_id="12345")
        _, text, _ = _send(reg)
        assert "Order: Eventbrite order 12345\n" in text

    def it_hides_the_status_while_it_is_confirmed_and_shows_any_other():
        offering = _class()
        _, text, _ = _send(_reg(offering))
        assert "Status" not in text
        mail.outbox = []
        send_admin_registration_notification(_reg(offering, email="sam@example.com", status="pending"))
        _, text, _ = _sent()
        assert "Status: Pending payment\n" in text

    def it_names_who_gave_a_gifted_seat():
        offering = _class()
        giver = _admin("giver@example.com")
        seat = offering.gift_seat("rosa@example.com", giver=giver)
        _, text, _ = _send(Registration.objects.get(pk=seat.pk))
        assert f"Paid: Gifted by {giver.staff_label} (free seat)\n" in text

    def it_names_the_buyer_of_a_gift_and_any_credit_or_balance():
        reg = _reg(_class(price_cents=12500), credit_cents=2500, payment_due_cents=0)
        context = admin_registration_context(reg)
        assert "$25.00 of it from credit" in context["paid_text"]

    def it_keeps_tracking_and_what_they_said_together_with_the_running_total():
        offering = _class()
        tags = {"came_from_source": "newsletter", "came_from_medium": "email", "came_from_campaign": "dec-catalog"}
        _reg(offering, email="sam@example.com", **tags)
        _, text, html = _send(_reg(offering, **tags))
        assert (
            "How they found us\nTracking: December class catalog email\nThey said: no answer\n"
            "That source so far: 2 sign-ups, $250.00\n"
        ) in text
        assert "That source so far: 2 sign-ups, $250.00" in html

    def it_links_the_class_page_and_the_roster():
        offering = _class()
        _, text, html = _send(_reg(offering))
        # The roster is a members host page: /classes/teach/ 404s on the classes host.
        roster = settings.MEMBER_BASE_URL + reverse("classes:teach_class_registrations", kwargs={"pk": offering.pk})
        hrefs = _hrefs(html)
        assert offering.public_url in hrefs
        assert roster in hrefs
        assert ">Open roster</a>" in html
        assert ">Class page</a>" in html
        assert f"Open roster: {roster}" in text
        assert f"Class page: {offering.public_url}" in text

    def it_ends_with_the_staff_footer_not_the_member_unsubscribe():
        _, text, html = _send(_reg(_class()))
        assert "class registration alerts are on for your admin account" in html
        assert "class registration alerts are on for your admin account" in text
        assert "/settings/?tab=notifications" in html
        assert "unsubscribe" not in html.lower()
        assert "unsubscribe" not in text.lower()
        assert "data-pl-footer-why" not in html

    def it_stays_well_under_the_gmail_clipping_size():
        _, _, html = _send(_reg(_class()))
        assert len(html.encode()) < 40_000

    def it_declares_its_language_and_draws_layout_tables_as_presentation():
        _, _, html = _send(_reg(_class()))
        assert '<html lang="en"' in html
        assert "<table" in html
        assert all('role="presentation"' in tag for tag in re.findall(r"<table[^>]*>", html))


def describe_the_callers():
    """Every path that confirms a seat still sends the Admins' copy."""

    def it_is_sent_for_a_free_seat():
        from classes.views import _announce_free_seat

        _admin()
        _announce_free_seat(_reg(_class(price_cents=0), amount_paid_cents=0))
        assert _sent()[0].endswith("· Free")

    def it_is_sent_for_a_stripe_payment():
        from classes.webhook_handlers import apply_paid_class_session

        _admin()
        reg = _reg(_class(), status="pending", stripe_session_id="cs_test_regemail")
        session = {"id": "cs_test_regemail", "payment_status": "paid", "payment_intent": "pi_1", "amount_total": 12500}
        assert apply_paid_class_session(reg.pk, session) == "confirmed"
        assert _sent()[0].startswith("New Registration! Intro to Block Printing · Sat Jan 10")

    def it_is_sent_by_the_gifted_seat_task():
        from classes.tasks import send_gifted_seat_notices

        offering = _class()
        seat = offering.gift_seat("rosa@example.com", giver=_admin("giver@example.com"))
        _admin()
        mail.outbox = []
        send_gifted_seat_notices.call(seat.pk)
        assert _sent()[0].endswith("· Gift")

    def it_is_sent_for_an_eventbrite_ticket():
        from classes import eventbrite_orders

        _admin()
        offering = _class()
        attendee = {"id": "a-1", "profile": {"first_name": "Dana", "last_name": "Example", "email": "dana@example.com"}}
        with (
            patch.object(eventbrite_orders, "_create_confirmed", return_value=_reg(offering)) as create,
            patch.object(eventbrite_orders, "send_eventbrite_oversold_alert", MagicMock()),
        ):
            eventbrite_orders._seat(offering, "o-1", "a-1", attendee)
        create.assert_called_once()
        assert _sent()[0].startswith("New Registration! Intro to Block Printing")


def describe_the_instructor_notice():
    def it_links_manage_my_class_on_the_members_host():
        from classes.emails import emit_instructor_new_registration
        from classes.factories import InstructorFactory

        offering = _class(instructor=InstructorFactory(user=UserFactory(email="teach@example.com")))
        emit_instructor_new_registration(_reg(offering))
        (msg,) = [m for m in mail.outbox if m.to == ["teach@example.com"]]
        manage = settings.MEMBER_BASE_URL + reverse("classes:teach_class_detail", kwargs={"pk": offering.pk})
        assert manage in _hrefs(msg.alternatives[0][0])
        assert f"Manage my class: {manage}" in msg.body
        assert ">Manage my class</a>" in msg.alternatives[0][0]


def describe_the_flat_staff_alert_body():
    """The other staff alerts still write their body as text; a URL in it must still be a link (2026-12-29)."""

    def it_links_a_url_and_still_escapes_markup():
        from classes.emails import _flat_text_email_html

        html = _flat_text_email_html("Registration: https://example.com/r/1/?a=1&b=2\n<b>Dana</b>")
        assert "https://example.com/r/1/?a=1&amp;b=2" in _hrefs(html)
        assert "&lt;b&gt;Dana&lt;/b&gt;" in html
