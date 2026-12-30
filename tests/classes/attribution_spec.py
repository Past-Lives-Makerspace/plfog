"""Every sale keeps where the buyer came from, past the end of one browser session (2026-12-29).

Before: the source lived only in the visitor's session, so a buyer who came back after two weeks, cleared
it, resumed an unfinished signup, claimed a waitlist place or had a seat restored was sold with no source.
"""

from __future__ import annotations

import datetime
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from billing.models import PaymentRefund
from classes import marketing
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassOffering, Registration
from core.visit_source import COOKIE_NAME

pytestmark = pytest.mark.django_db

CHECKOUT = {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}

_SIGN_UP = {
    "first_name": "Quill",
    "last_name": "Marbeck",
    "email": "quill@example.com",
    "liability_signature": "Quill Marbeck",
    "accepts_liability": "on",
}


def _run(price_cents: int = 8500, capacity: int = 6) -> ClassOffering:
    run = ClassOfferingFactory(
        category=CategoryFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=price_cents,
        capacity=capacity,
    )
    start = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=3))
    return run


def _flush_session(client) -> None:
    """The session ends (two weeks passed, or another subdomain) while the browser keeps its cookies."""
    session = client.session
    session.flush()
    client.cookies.pop("sessionid", None)


def describe_a_signup_after_the_session_is_gone():
    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_keeps_the_tagged_link_they_first_landed_by(_checkout, client):
        run = _run()
        client.get(f"{run.public_path}?utm_source=instagram&utm_medium=paid&utm_campaign=wheel-101")
        assert COOKIE_NAME in client.cookies
        _flush_session(client)

        client.post(run.register_path, data=_SIGN_UP)

        row = Registration.objects.get(class_offering=run)
        assert (row.came_from_source, row.came_from_medium, row.came_from_campaign) == (
            "instagram",
            "paid",
            "wheel-101",
        )
        assert (row.first_source, row.first_campaign) == ("instagram", "wheel-101")

    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_keeps_the_first_touch_and_the_last_one(_checkout, client):
        run = _run()
        client.get(f"{run.public_path}?utm_source=instagram&utm_medium=paid")
        _flush_session(client)
        client.get(f"{run.public_path}?utm_source=newsletter&utm_medium=email&utm_campaign=jan-catalog")

        client.post(run.register_path, data=_SIGN_UP)

        row = Registration.objects.get(class_offering=run)
        assert (row.first_source, row.first_medium) == ("instagram", "paid")
        assert (row.came_from_source, row.came_from_campaign) == ("newsletter", "jan-catalog")

    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_records_an_untagged_meta_ad_click(_checkout, client):
        run = _run()
        client.get(f"{run.public_path}?fbclid=IwAR0abc", HTTP_REFERER="https://l.facebook.com/")

        client.post(run.register_path, data=_SIGN_UP)

        row = Registration.objects.get(class_offering=run)
        assert (row.came_from_source, row.came_from_medium, row.click_id_kind) == ("facebook", "paid_or_social", "meta")


def describe_a_resumed_signup():
    @patch("billing.stripe_utils.retrieve_checkout_session")
    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_stamps_a_blank_pending_row_it_goes_back_to(_checkout, retrieve, client):
        run = _run()
        row = RegistrationFactory(
            class_offering=run,
            email="quill@example.com",
            status=Registration.Status.PENDING,
            stripe_session_id="cs_old",
            amount_paid_cents=8500,
        )
        retrieve.return_value = {
            "id": "cs_old",
            "url": CHECKOUT["url"],
            "status": "open",
            "payment_status": "unpaid",
            "amount_total": 8500,
        }
        session = client.session
        session["classes_registration_pks"] = [row.pk]
        session.save()
        client.get(f"{run.public_path}?utm_source=nextdoor&utm_medium=social")

        client.post(run.register_path, data=_SIGN_UP)

        row.refresh_from_db()
        assert (row.came_from_source, row.came_from_medium, row.first_source) == ("nextdoor", "social", "nextdoor")

    @patch("billing.stripe_utils.retrieve_checkout_session")
    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_never_overwrites_a_source_the_row_already_has(_checkout, retrieve, client):
        run = _run()
        row = RegistrationFactory(
            class_offering=run,
            email="quill@example.com",
            status=Registration.Status.PENDING,
            stripe_session_id="cs_old",
            amount_paid_cents=8500,
            came_from_source="craigslist",
        )
        retrieve.return_value = {
            "id": "cs_old",
            "url": CHECKOUT["url"],
            "status": "open",
            "payment_status": "unpaid",
            "amount_total": 8500,
        }
        session = client.session
        session["classes_registration_pks"] = [row.pk]
        session.save()
        client.get(f"{run.public_path}?utm_source=nextdoor")

        client.post(run.register_path, data=_SIGN_UP)

        row.refresh_from_db()
        assert (row.came_from_source, row.first_source) == ("craigslist", "")


def describe_a_waitlist_claim():
    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_stamps_the_row_that_was_waiting(_checkout, client):
        run = _run()
        waiting = RegistrationFactory(
            class_offering=run,
            email="quill@example.com",
            status=Registration.Status.WAITLISTED,
            waitlist_notified_at=timezone.now(),
        )
        client.get(f"{run.public_path}?utm_source=newsletter&utm_medium=email")

        client.post(f"{run.register_path}?waitlist_token={waiting.self_serve_token}", data=_SIGN_UP)

        waiting.refresh_from_db()
        assert waiting.status == Registration.Status.PENDING
        assert (waiting.came_from_source, waiting.came_from_medium) == ("newsletter", "email")

    @patch("billing.stripe_utils.create_class_checkout_session", return_value=CHECKOUT)
    def it_saves_nothing_when_the_browser_remembers_nothing(_checkout, client):
        run = _run()
        waiting = RegistrationFactory(
            class_offering=run,
            email="quill@example.com",
            status=Registration.Status.WAITLISTED,
            waitlist_notified_at=timezone.now(),
        )

        client.post(f"{run.register_path}?waitlist_token={waiting.self_serve_token}", data=_SIGN_UP)

        waiting.refresh_from_db()
        assert (waiting.came_from_source, waiting.came_from_site, waiting.first_source) == ("", "", "")


def describe_a_restored_seat():
    @patch("classes.services.mailchimp_subscribe.subscribe_registration")
    def it_keeps_where_the_refunded_buyer_came_from(_subscribe):
        run = _run(price_cents=37500)
        row = RegistrationFactory(
            class_offering=run,
            status=Registration.Status.REFUNDED,
            amount_paid_cents=37500,
            stripe_payment_id="pi_test_1",
            cancelled_at=timezone.now(),
            came_from_source="instagram",
            came_from_medium="paid",
            came_from_campaign="wheel-101",
            came_from_site="",
            came_via="website · homepage",
            first_source="facebook",
            first_medium="paid_or_social",
            first_site="",
            click_id_kind="meta",
        )
        PaymentRefund.objects.create(registration=row, amount_cents=37500, status=PaymentRefund.Status.SUCCEEDED)

        seat = row.restore(actor=UserFactory(), charge=Registration.RestoreCharge.PAYMENT_LINK)

        assert seat.pk != row.pk
        assert (seat.came_from_source, seat.came_from_medium, seat.came_from_campaign, seat.came_via) == (
            "instagram",
            "paid",
            "wheel-101",
            "website · homepage",
        )
        assert (seat.first_source, seat.first_medium, seat.click_id_kind) == ("facebook", "paid_or_social", "meta")


def describe_staff_see_the_first_touch():
    def it_names_the_first_touch_after_the_last_when_they_differ():
        row = RegistrationFactory(
            came_from_source="newsletter", came_from_campaign="holiday-hours", first_source="nextdoor"
        )
        assert marketing.came_from(row) == (
            "Past Lives newsletter (holiday-hours); first came from Past Lives Makerspace Nextdoor page"
        )

    def it_names_a_first_website_with_no_tag():
        row = RegistrationFactory(came_from_source="nextdoor", first_site="google.com")
        assert marketing.came_from(row).endswith("; first came from google.com (another website)")

    def it_says_nothing_more_when_the_first_touch_was_the_same():
        row = RegistrationFactory(came_from_source="nextdoor", first_source="nextdoor")
        assert marketing.came_from(row) == "Past Lives Makerspace Nextdoor page"

    def it_names_a_meta_click_honestly():
        row = RegistrationFactory(came_from_source="instagram", came_from_medium="paid_or_social", click_id_kind="meta")
        assert marketing.came_from(row) == "Instagram link with Meta's click ID (an ad or a post; Meta doesn't say)"

    def it_names_a_google_ads_click():
        row = RegistrationFactory(came_from_source="google", came_from_medium="cpc", click_id_kind="google")
        assert marketing.came_from(row) == "Google ad"


def describe_attribution_gaps():
    def _at(day: datetime.date, **fields) -> Registration:
        row = RegistrationFactory(status=Registration.Status.CONFIRMED, **fields)
        when = timezone.make_aware(datetime.datetime.combine(day, datetime.time(12)))
        Registration.objects.filter(pk=row.pk).update(registered_at=when)
        return row

    def it_counts_confirmed_site_sales_with_no_source_by_month_and_writes_nothing():
        _at(datetime.date(2026, 11, 3), email="returning@example.com", came_from_source="instagram")
        _at(datetime.date(2026, 11, 20), email="blank-nov@example.com")
        _at(datetime.date(2026, 12, 2), email="returning@example.com")
        _at(datetime.date(2026, 12, 4), email="new@example.com")
        _at(datetime.date(2026, 12, 5), email="sited@example.com", came_from_site="google.com")
        _at(datetime.date(2026, 12, 6), email="eb@example.com", source=Registration.Source.EVENTBRITE)
        RegistrationFactory(status=Registration.Status.PENDING, email="pending@example.com")
        before = list(Registration.objects.values_list("pk", "came_from_source", "came_from_site").order_by("pk"))
        out = StringIO()

        call_command("attribution_gaps", stdout=out)

        assert out.getvalue().splitlines() == [
            "month    confirmed  no source  of those, email seen before",
            "2026-11          2          1                            0",
            "2026-12          3          2                            1",
            "total            5          3                            1",
        ]
        after = list(Registration.objects.values_list("pk", "came_from_source", "came_from_site").order_by("pk"))
        assert after == before

    def it_says_so_when_there_are_no_sales():
        out = StringIO()
        call_command("attribution_gaps", stdout=out)
        assert out.getvalue().strip() == "No confirmed sign-ups made on this site yet."
