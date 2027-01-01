"""How far people get in the class sign-up form (#1937): what one visit counts, and what it never touches.

The browser's reports are posted here as ``static/js/checkout_counts.js`` posts them; the browser itself is
``tests/e2e/checkout_report_spec.py``, and the page that shows the numbers ``tests/hub/checkout_report_spec.py``.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from django.core.cache import cache
from django.db import DatabaseError, connection, models
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from classes import checkout_visits, views
from classes.factories import ClassSessionFactory, DiscountCodeFactory, RegistrationFactory
from classes.models import CheckoutCount, ClassCheckoutCount, ClassOffering, Registration
from classes.webhook_handlers import handle_checkout_session_completed
from tests.classes.seat_orders import (
    BUYER,
    CHECKOUT,
    JORDAN,
    SAM,
    checkout_session,
    order,
    paid_class,
    paid_event,
    seats_on,
)

pytestmark = pytest.mark.django_db

Part = CheckoutCount.Part
Reason = CheckoutCount.Reason
ALL_PARTS = [str(part) for part in Part]
TO_PAYMENT = ALL_PARTS[:-1]
TO_NEXT = ALL_PARTS[:-2]
RETRIEVE = "billing.stripe_utils.retrieve_checkout_session"


@pytest.fixture(autouse=True)
def _fresh_limits() -> None:
    cache.clear()


def _url(offering: ClassOffering) -> str:
    return reverse("classes:checkout_count", kwargs=offering.register_kwargs)


def _report(client: Client, offering: ClassOffering, part: str, *reasons: str) -> int:
    return client.post(_url(offering), {"part": part, "reason": list(reasons)}).status_code


def _counts() -> dict[str, int]:
    return {row.key: row.count for row in CheckoutCount.objects.all()}


def _parts(*names: str, times: int = 1) -> dict[str, int]:
    return dict.fromkeys(names, times)


def _signup(**extra: str) -> dict[str, str]:
    """The one seat form, filled in and signed."""
    return {**BUYER, "liability_signature": "Kristen Alvarez", "accepts_liability": "on", **extra}


def _pay(event: dict[str, Any], capture: Any) -> None:
    with capture(execute=True):
        handle_checkout_session_completed(event)


def describe_the_stored_rows():
    def it_holds_a_date_a_part_or_reason_and_a_count_and_nothing_else():
        fields = {field.name: type(field) for field in CheckoutCount._meta.get_fields()}
        assert fields == {
            "id": models.BigAutoField,
            "day": models.DateField,
            "key": models.CharField,
            "count": models.PositiveIntegerField,
        }
        keys = {key for key, _ in CheckoutCount._meta.get_field("key").choices}  # type: ignore[union-attr]
        assert keys == set(Part.values) | set(Reason.values)

    def it_files_every_reason_under_a_part_of_the_form():
        assert set(CheckoutCount.REASON_PARTS) == set(Reason)

    def it_reads_as_a_total():
        row = CheckoutCount(day=date(2027, 1, 5), key=Part.WAIVER, count=3)
        assert str(row) == "Waiver on 2027-01-05: 3"

    def it_adds_to_a_row_another_visitor_wrote_first():
        CheckoutCount.objects.create(day=date(2027, 1, 5), key=Part.OPENED, count=4)
        real = models.QuerySet.update
        missed: list[bool] = []

        def misses_once(self: Any, **kwargs: Any) -> int:
            if not missed:
                missed.append(True)
                return 0
            return real(self, **kwargs)

        class_record_id = paid_class().class_record_id
        with patch.object(models.QuerySet, "update", misses_once):
            CheckoutCount.objects.add(date(2027, 1, 5), [Part.OPENED], class_record_id)
        assert _counts() == {"opened": 5}


def describe_the_counts_by_class():
    def _by_class(offering: ClassOffering) -> dict[str, int]:
        return dict(ClassCheckoutCount.objects.filter(class_record=offering.class_record).values_list("part", "count"))

    def it_holds_a_date_a_part_a_class_and_a_count_and_nothing_else():
        fields = {field.name for field in ClassCheckoutCount._meta.get_fields()}
        assert fields == {"id", "day", "part", "class_record", "count"}
        assert dict(ClassCheckoutCount._meta.get_field("part").choices or []) == dict(Part.choices)

    def it_reads_as_a_total():
        row = ClassCheckoutCount(
            day=date(2027, 1, 5), part=Part.WAIVER, count=3, class_record=paid_class(title="Weaving").class_record
        )
        assert str(row) == "Weaving, Waiver on 2027-01-05: 3"

    def it_counts_each_class_apart_and_the_page_together(client: Client):
        first, second = paid_class(), paid_class(title="Weaving")
        _report(client, first, "details")
        _report(client, second, "opened")
        _report(Client(), second, "opened")
        assert _by_class(first) == _parts("opened", "details")
        assert _by_class(second) == {"opened": 2}
        assert _counts() == {"opened": 3, "details": 1}

    def it_counts_every_date_of_a_class_as_one(client: Client):
        offering = paid_class()
        _report(client, offering, "opened")
        _report(Client(), paid_class(slug="another-date", class_record=offering.class_record), "opened")
        assert _by_class(offering) == {"opened": 2}

    def it_leaves_the_reasons_to_the_page(client: Client):
        offering = paid_class()
        _report(client, offering, "next", "not_signed")
        assert _by_class(offering) == _parts(*TO_NEXT) and _counts()["not_signed"] == 1

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_paid_sign_up_for_its_class(
        mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        _pay(paid_event(mock_checkout), django_capture_on_commit_callbacks)
        assert _by_class(offering) == _parts(*ALL_PARTS)

    def it_goes_with_its_class_and_leaves_the_page_whole(client: Client):
        offering = paid_class()
        _report(client, offering, "opened")
        offering.delete()
        assert not ClassCheckoutCount.objects.exists() and _counts() == {"opened": 1}

    def it_still_counts_beside_the_release_before_it(client: Client):
        """The old code adds to the page's total alone while a deploy is under way."""
        offering = paid_class()
        _report(client, offering, "opened")
        CheckoutCount.objects.filter(key=Part.OPENED).update(count=models.F("count") + 1)
        _report(Client(), offering, "opened")
        assert _counts() == {"opened": 3} and _by_class(offering) == {"opened": 2}


def describe_a_visit():
    def it_counts_each_part_once(client: Client):
        offering = paid_class()
        for reached, part in enumerate(ALL_PARTS[:4], start=1):
            assert _report(client, offering, part) == 204
            assert _counts() == _parts(*ALL_PARTS[:reached])

    def it_counts_nothing_again_when_the_form_is_reloaded(client: Client):
        offering = paid_class()
        for part in ("opened", "details", "opened", "details", "opened"):
            _report(client, offering, part)
        assert _counts() == _parts("opened", "details")

    def it_counts_the_parts_skipped_on_the_way(client: Client):
        offering = paid_class()
        _report(client, offering, "opened")
        _report(client, offering, "waiver")
        assert _counts() == _parts("opened", "details", "questions", "waiver")
        _report(client, offering, "questions")
        assert _counts() == _parts("opened", "details", "questions", "waiver")

    def it_is_the_same_visit_on_another_date_of_the_class(client: Client):
        offering = paid_class()
        other = paid_class(slug="another-date", class_record=offering.class_record)
        _report(client, offering, "opened")
        _report(client, other, "opened")
        assert other.pk != offering.pk and _counts() == _parts("opened")

    def it_is_another_visit_for_another_class_or_another_person(client: Client):
        offering = paid_class()
        _report(client, offering, "opened")
        _report(client, paid_class(title="Weaving"), "opened")
        _report(Client(), offering, "opened")
        assert _counts() == _parts("opened", times=3)

    def it_counts_on_the_day_it_opened(client: Client, monkeypatch: pytest.MonkeyPatch):
        offering = paid_class()
        opened = timezone.now() + timedelta(days=1)
        monkeypatch.setattr("django.utils.timezone.now", lambda: opened)
        _report(client, offering, "opened")
        monkeypatch.setattr("django.utils.timezone.now", lambda: opened + timedelta(days=1))
        _report(client, offering, "waiver")
        day = timezone.localdate(opened)
        assert set(CheckoutCount.objects.values_list("day", flat=True)) == {day}

    def it_counts_a_portland_day(client: Client, monkeypatch: pytest.MonkeyPatch):
        offering = paid_class()
        late = datetime(2027, 1, 31, 23, 30, tzinfo=ZoneInfo("America/Los_Angeles"))
        ClassSessionFactory(
            class_offering=offering, starts_at=late + timedelta(days=9), ends_at=late + timedelta(days=9, hours=2)
        )
        monkeypatch.setattr("django.utils.timezone.now", lambda: late)
        _report(client, offering, "opened")
        assert CheckoutCount.objects.get().day == date(2027, 1, 31)

    def it_counts_nothing_when_the_server_draws_the_page(client: Client):
        client.get(paid_class().register_path)
        assert _counts() == {}


def describe_the_page():
    def it_says_where_to_report_and_which_field_gives_which_reason(client: Client):
        offering = paid_class()
        body = client.get(offering.register_path).content.decode()
        assert f'data-checkout-count="{_url(offering)}"' in body
        assert "js/checkout_counts" in body and 'id="pl-checkout-reasons"' in body
        for part in ("details", "questions", "waiver"):
            assert f'data-checkout-part="{part}"' in body

    def it_reports_nothing_on_the_waitlist(client: Client):
        body = client.get(paid_class().register_path + "?waitlist=1").content.decode()
        assert "data-checkout-count" not in body and "js/checkout_counts" not in body


def describe_the_address_that_receives_the_counts():
    @pytest.mark.parametrize(
        "sent",
        [
            {},
            {"part": "elsewhere"},
            {"part": "payment"},
            {"part": "signed_up"},
            {"part": "next", "reason": "because"},
            {"part": "opened", "reason": "not_signed"},
        ],
    )
    def it_stores_nothing_for_what_it_does_not_know(client: Client, sent: dict[str, str]):
        assert client.post(_url(paid_class()), sent).status_code == 400
        assert _counts() == {} and checkout_visits.SESSION_KEY not in client.session

    def it_takes_a_post_only(client: Client):
        assert client.get(_url(paid_class())).status_code == 405

    def it_keeps_csrf_on():
        client = Client(enforce_csrf_checks=True)
        assert _report(client, paid_class(), "opened") == 403
        assert _counts() == {}

    def it_knows_only_classes_the_public_can_see(client: Client):
        assert _report(client, paid_class(status=ClassOffering.Status.DRAFT), "opened") == 404

    def it_stops_listening_to_an_address_that_sends_too_many(client: Client, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(views, "CHECKOUT_COUNT_HOURLY_LIMIT", 2)
        offering = paid_class()
        assert [_report(client, offering, part) for part in ("opened", "details", "waiver")] == [204, 204, 429]
        assert _counts() == _parts("opened", "details")

    @pytest.mark.parametrize(
        "agent",
        [
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/159.0.0.0 Safari/537.36 (compatible; "
            "meta-webindexer/1.1 (+https://developers.facebook.com/docs/sharing/webmasters/crawler))",
            "Mozilla/5.0 AppleWebKit/537.36 (compatible; Googlebot/2.1; +http://www.google.com/bot.html) Chrome/159.0",
            "facebookexternalhit/1.1",
            "meta-externalagent/1.1",
        ],
    )
    def it_counts_nothing_for_a_crawler(client: Client, agent: str):
        sent = client.post(_url(paid_class()), {"part": "opened"}, headers={"User-Agent": agent})
        assert sent.status_code == 204
        assert _counts() == {}

    @pytest.mark.parametrize(
        "agent",
        [
            "",
            "Mozilla/5.0 (Linux; Android 14; CUBOT KINGKONG 9) AppleWebKit/537.36 Chrome/159.0 Mobile Safari/537.36",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1 [FBAN/FBIOS;FBAV/500.0]",
        ],
    )
    def it_counts_a_person_on_any_phone_or_in_the_facebook_app(client: Client, agent: str):
        client.post(_url(paid_class()), {"part": "opened"}, headers={"User-Agent": agent})
        assert _counts() == _parts("opened")

    def it_never_writes_an_old_session_back(client: Client):
        """A report crossing a sign-up keeps what the sign-up wrote on the session meanwhile."""
        offering = paid_class()
        _report(client, offering, "opened")
        real = checkout_visits.report

        def while_the_signup_saves(request: Any, *args: Any) -> None:
            assert request.session.get(checkout_visits.SESSION_KEY)  # this request has read its copy
            other = type(request.session)(request.session.session_key)
            other[views._SESSION_REGISTRATION_KEY] = [41]
            other.save()
            real(request, *args)

        with patch.object(checkout_visits, "report", while_the_signup_saves):
            assert _report(client, offering, "details") == 204
        assert client.session[views._SESSION_REGISTRATION_KEY] == [41]
        assert client.session[checkout_visits.SESSION_KEY][str(offering.class_record_id)]["part"] == "details"

    @pytest.mark.postgres_only
    def it_locks_the_session_row_while_it_reads_and_saves_it(client: Client):
        offering = paid_class()
        _report(client, offering, "opened")
        with CaptureQueriesContext(connection) as queries:
            _report(client, offering, "details")
        assert [q["sql"] for q in queries if "django_session" in q["sql"] and "FOR UPDATE" in q["sql"]]


def describe_pressing_next():
    def it_counts_a_press_the_browser_refused_with_each_reason_once(client: Client):
        offering = paid_class()
        _report(client, offering, "next", "not_signed", "not_ticked", "not_signed")
        assert _counts() == {**_parts(*TO_NEXT), "not_signed": 1, "not_ticked": 1}

    def it_counts_the_reason_each_time_but_the_part_once(client: Client):
        offering = paid_class()
        for _ in range(3):
            _report(client, offering, "next", "not_signed")
        assert _counts() == {**_parts(*TO_NEXT), "not_signed": 3}

    @pytest.mark.parametrize(
        ("sent", "reason"),
        [
            ({"liability_signature": ""}, "not_signed"),
            ({"accepts_liability": ""}, "not_ticked"),
            ({"discount_code": "NOPE"}, "bad_discount"),
            ({"first_name": ""}, "no_name"),
            ({"email": "kristen"}, "bad_email"),
            ({"phone": "5" * 200}, "other"),
        ],
    )
    def it_counts_what_our_own_checks_refused(client: Client, sent: dict[str, str], reason: str):
        response = client.post(paid_class().register_path, _signup(**sent))
        assert response.status_code == 200
        assert _counts() == {**_parts(*TO_NEXT), reason: 1}

    def it_counts_a_class_that_filled_up_under_an_order(client: Client):
        seats_on()
        offering = paid_class(capacity=2)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        client.post(offering.register_path, order("me", JORDAN))
        assert _counts() == {**_parts(*TO_NEXT), "class_full": 1}

    def it_counts_an_order_sent_after_the_last_seat_went(client: Client):
        seats_on()
        offering = paid_class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        client.post(offering.register_path, order("me", JORDAN))
        assert _counts() == {**_parts(*TO_NEXT), "class_full": 1}

    def it_counts_another_persons_missing_details(client: Client):
        seats_on()
        client.post(paid_class().register_path, order("me", {**JORDAN, "email": ""}))
        assert _counts() == {**_parts(*TO_NEXT), "guest_details": 1}

    def it_tells_an_email_we_cannot_seat_from_one_mistyped(client: Client):
        seats_on()
        offering = paid_class()
        RegistrationFactory(class_offering=offering, email=BUYER["email"], status=Registration.Status.CONFIRMED)
        client.post(offering.register_path, order("me", JORDAN))
        assert _counts() == {**_parts(*TO_NEXT), "email_refused": 1}

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_press_answered_with_the_form_again(_mock: Any, client: Client):
        from billing.exceptions import CreditChangedError

        with patch("billing.credit_spend.hold_for_registration", side_effect=CreditChangedError()):
            response = client.post(paid_class().register_path, _signup())
        assert response.status_code == 302
        assert _counts() == {**_parts(*TO_NEXT), "changed": 1}

    def it_counts_nothing_for_the_waitlist(client: Client):
        offering = paid_class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        client.post(offering.register_path, _signup(liability_signature=""))
        client.post(offering.register_path, _signup())
        assert offering.registrations.filter(status=Registration.Status.WAITLISTED).count() == 1
        assert _counts() == {}


def describe_paying():
    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_the_payment_page_then_the_sign_up_when_the_payment_confirms(
        mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        assert _counts() == _parts(*TO_PAYMENT)

        client.get(reverse("classes:register_success", kwargs=offering.register_kwargs))
        assert _counts() == _parts(*TO_PAYMENT)

        event = paid_event(mock_checkout)
        _pay(event, django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS)
        _pay(event, django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS)

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_payment_on_the_day_the_form_was_opened(
        mock_checkout: Any, client: Client, monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        opened = timezone.now()
        client.post(offering.register_path, _signup())
        monkeypatch.setattr("django.utils.timezone.now", lambda: opened + timedelta(days=2))
        _pay(paid_event(mock_checkout), django_capture_on_commit_callbacks)
        assert CheckoutCount.objects.get(key=Part.SIGNED_UP).day == timezone.localdate(opened)

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_group_order_as_one_visit(
        mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        seats_on()
        offering = paid_class()
        client.post(offering.register_path, order("me", JORDAN, SAM))
        event = paid_event(mock_checkout)
        _pay(event, django_capture_on_commit_callbacks)
        _pay(event, django_capture_on_commit_callbacks)
        assert offering.registrations.filter(status=Registration.Status.CONFIRMED).count() == 3
        assert _counts() == _parts(*ALL_PARTS)

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_payment_the_sweep_finds_once(
        mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        event = paid_event(mock_checkout)
        session = {**event["data"]["object"], "status": "complete"}
        later = timezone.now() + timedelta(days=2)
        with patch(RETRIEVE, return_value=session), django_capture_on_commit_callbacks(execute=True):
            assert Registration.objects.release_abandoned_holds(now=later) == (0, 1)
        _pay(event, django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS)

    def it_leaves_out_a_sign_up_that_never_opened_the_form(django_capture_on_commit_callbacks: Any):
        registration = RegistrationFactory(class_offering=paid_class(), status=Registration.Status.PENDING)
        session = {
            "id": "cs_by_hand",
            "payment_status": "paid",
            "payment_intent": "pi_by_hand",
            "amount_total": 4500,
            "metadata": {"kind": "class_registration", "registration_id": str(registration.pk)},
        }
        _pay({"data": {"object": session}}, django_capture_on_commit_callbacks)
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED and _counts() == {}

    @patch(CHECKOUT, return_value=checkout_session())
    def it_counts_a_visitor_back_from_the_payment_page_once(mock_checkout: Any, client: Client):
        offering = paid_class()
        client.post(offering.register_path, _signup())
        session = {**checkout_session(), "status": "open", "payment_status": "unpaid", "amount_total": 4500}
        with patch(RETRIEVE, return_value=session):
            response = client.post(offering.register_path, _signup())
        assert response["Location"] == checkout_session()["url"] and mock_checkout.call_count == 1
        assert _counts() == _parts(*TO_PAYMENT)

    @pytest.mark.parametrize("seats", [False, True])
    def it_counts_a_free_class_straight_through(client: Client, seats: bool):
        offering = paid_class(price_cents=0)
        if seats:
            seats_on()
        client.post(offering.register_path, order("me", JORDAN) if seats else _signup())
        assert _counts() == _parts(*ALL_PARTS)

    def it_counts_a_code_that_pays_for_everything_straight_through(client: Client):
        DiscountCodeFactory(code="ALLOFIT", discount_pct=100, class_offering=None)
        client.post(paid_class().register_path, _signup(discount_code="ALLOFIT"))
        assert _counts() == _parts(*ALL_PARTS)


def describe_one_visitor_signing_up_again():
    """A visit is one attempt: what starts another one, and what goes on with the same one."""

    def _checkout(client: Client, offering: ClassOffering, number: int, **sent: str) -> dict[str, Any]:
        """Take a sign-up to a payment page of its own; returns the event Stripe sends when it is paid."""
        with patch(CHECKOUT, return_value=checkout_session(f"cs_{number}")) as mock_checkout:
            client.post(offering.register_path, _signup(**sent))
        return paid_event(mock_checkout, payment_intent=f"pi_{number}")

    def _dates(offering: ClassOffering) -> ClassOffering:
        return paid_class(slug="other-dates", class_record=offering.class_record)

    def it_counts_a_sign_up_for_other_dates_after_cancelling_a_paid_one(
        client: Client, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        _pay(_checkout(client, offering, 1), django_capture_on_commit_callbacks)
        offering.registrations.get().cancel(reason="Plans changed")
        _pay(_checkout(client, _dates(offering), 2), django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS, times=2)

    def it_counts_two_checkouts_on_two_dates_both_paid(client: Client, django_capture_on_commit_callbacks: Any):
        offering = paid_class()
        events = [_checkout(client, offering, 1), _checkout(client, _dates(offering), 2)]
        assert _counts() == _parts(*TO_PAYMENT, times=2)
        for event in events:
            _pay(event, django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS, times=2)

    def it_goes_on_with_the_visit_after_going_back_and_picking_other_dates(client: Client):
        offering = paid_class()
        _checkout(client, offering, 1)
        token = offering.registrations.get().self_serve_token
        with patch("billing.stripe_utils.expire_checkout_session"):
            client.get(reverse("classes:register_cancelled", kwargs=offering.register_kwargs), {"reg": token})
        _checkout(client, _dates(offering), 2)
        assert _counts() == _parts(*TO_PAYMENT)

    def it_counts_a_class_taken_again_on_the_day_it_is_taken_again(
        client: Client, monkeypatch: pytest.MonkeyPatch, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        first = timezone.now()
        _pay(_checkout(client, offering, 1), django_capture_on_commit_callbacks)
        monkeypatch.setattr("django.utils.timezone.now", lambda: first + timedelta(days=3))
        again = _dates(offering)
        _report(client, again, "opened")
        assert _counts() == _parts(*ALL_PARTS)  # opening the form alone starts nothing
        _pay(_checkout(client, again, 2), django_capture_on_commit_callbacks)
        for day in (first, first + timedelta(days=3)):
            rows = CheckoutCount.objects.filter(day=timezone.localdate(day))
            assert dict(rows.values_list("key", "count")) == _parts(*ALL_PARTS)

    def it_counts_a_free_class_taken_again(client: Client):
        offering = paid_class(price_cents=0)
        client.post(offering.register_path, _signup())
        client.post(offering.register_path, _signup(email="second@example.com"))
        assert _counts() == _parts(*ALL_PARTS, times=2)

    @pytest.mark.parametrize("by_browser", [False, True])
    def it_starts_one_visit_however_often_next_is_refused(
        client: Client, by_browser: bool, django_capture_on_commit_callbacks: Any
    ):
        offering = paid_class()
        _pay(_checkout(client, offering, 1), django_capture_on_commit_callbacks)
        again = _dates(offering)
        for _ in range(2):
            if by_browser:
                _report(client, again, "next", "not_signed")
            else:
                client.post(again.register_path, _signup(liability_signature=""))
        refused = {**_parts(*TO_NEXT, times=2), "payment": 1, "signed_up": 1, "not_signed": 2}
        assert _counts() == refused
        _pay(_checkout(client, again, 2), django_capture_on_commit_callbacks)
        assert _counts() == {**_parts(*ALL_PARTS, times=2), "not_signed": 2}

    def it_goes_on_with_an_unpaid_sign_up_resumed_at_another_price(
        client: Client, django_capture_on_commit_callbacks: Any
    ):
        DiscountCodeFactory(code="HALF", discount_pct=50, class_offering=None)
        offering = paid_class()
        _checkout(client, offering, 1)
        session = {**checkout_session("cs_1"), "status": "open", "payment_status": "unpaid", "amount_total": 4500}
        with patch(RETRIEVE, return_value=session), patch("billing.stripe_utils.expire_checkout_session"):
            event = _checkout(client, offering, 2, discount_code="HALF")
        assert offering.registrations.count() == 1 and _counts() == _parts(*TO_PAYMENT)
        _pay(event, django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS)

    def it_goes_on_with_a_group_order_started_again(client: Client, django_capture_on_commit_callbacks: Any):
        seats_on()
        offering = paid_class()
        with patch(CHECKOUT, return_value=checkout_session("cs_1")):
            client.post(offering.register_path, order("me", JORDAN))
        with (
            patch(CHECKOUT, return_value=checkout_session("cs_2")) as mock_checkout,
            patch("billing.stripe_utils.expire_checkout_session"),
        ):
            client.post(offering.register_path, order("me", JORDAN, SAM))
        assert _counts() == _parts(*TO_PAYMENT)
        _pay(paid_event(mock_checkout), django_capture_on_commit_callbacks)
        assert _counts() == _parts(*ALL_PARTS)


def describe_when_counting_fails():
    @pytest.fixture(autouse=True)
    def _broken(monkeypatch: pytest.MonkeyPatch) -> None:
        def fails(*args: Any) -> None:
            raise DatabaseError("no such table")

        monkeypatch.setattr(CheckoutCount.objects, "add", fails)

    def it_still_signs_up_for_a_free_class(client: Client):
        offering = paid_class(price_cents=0)
        assert client.post(offering.register_path, _signup()).status_code == 302
        assert offering.registrations.get().status == Registration.Status.CONFIRMED

    @patch(CHECKOUT, return_value=checkout_session())
    def it_still_takes_the_payment(mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any):
        offering = paid_class()
        response = client.post(offering.register_path, _signup())
        assert response["Location"] == checkout_session()["url"]
        event = paid_event(mock_checkout)
        event["data"]["object"]["metadata"][checkout_visits.METADATA_KEY] = "2027-01-05"
        _pay(event, django_capture_on_commit_callbacks)
        assert offering.registrations.get().status == Registration.Status.CONFIRMED

    @patch(CHECKOUT, return_value=checkout_session())
    def it_still_reaches_the_payment_page_when_the_visit_cannot_be_read(mock_checkout: Any, client: Client):
        offering = paid_class()
        with patch.object(checkout_visits, "_visit", side_effect=ValueError("not a visit")):
            response = client.post(offering.register_path, _signup())
        assert response["Location"] == checkout_session()["url"]
        assert checkout_visits.METADATA_KEY not in mock_checkout.call_args.kwargs["metadata"]

    @patch(CHECKOUT, return_value=checkout_session())
    def it_still_confirms_when_the_seats_cannot_be_read(
        mock_checkout: Any, client: Client, django_capture_on_commit_callbacks: Any
    ):
        """A statement the database refuses, which would spoil the payment's transaction without a savepoint."""
        offering = paid_class()
        client.post(offering.register_path, _signup())

        def refused_by_the_database(*args: Any, **kwargs: Any) -> Any:
            return models.QuerySet(Registration).extra(where=["no_such_column = 1"])

        event = paid_event(mock_checkout)
        event["data"]["object"]["metadata"][checkout_visits.METADATA_KEY] = "2027-01-05"
        broken = type("Broken", (), {"objects": type("M", (), {"filter": refused_by_the_database})()})
        broken.Status = Registration.Status  # type: ignore[attr-defined]
        with patch.object(checkout_visits, "Registration", broken):
            _pay(event, django_capture_on_commit_callbacks)
        assert offering.registrations.get().status == Registration.Status.CONFIRMED

    def it_answers_the_browser_all_the_same(client: Client):
        assert _report(client, paid_class(), "opened") == 204
