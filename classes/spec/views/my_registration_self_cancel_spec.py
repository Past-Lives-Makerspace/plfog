"""BDD specs for the registrant's own cancel on their self-serve page (#1450).

The confirm dialog says which applies before they click, and an on-time cancel refunds them.
"""

from __future__ import annotations

from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from billing.models import PaymentRefund
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import ClassOffering, Registration, RegistrationGift

pytestmark = pytest.mark.django_db

_serial = count(1)
LATE = "Cancelling within 48 hours of class is not refunded."


def _stripe_ok(**kwargs: Any) -> dict[str, Any]:
    return {"id": f"re_view_{next(_serial)}", "status": "succeeded", "amount": kwargs["amount_cents"]}


@pytest.fixture
def mock_create() -> Any:
    with patch("billing.stripe_utils.create_refund", side_effect=_stripe_ok) as mocked:
        yield mocked


def _signup(starts_in: timedelta, **overrides: Any) -> Registration:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED)
    starts = timezone.now() + starts_in
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    defaults: dict[str, Any] = {
        "class_offering": offering,
        "status": Registration.Status.CONFIRMED,
        "amount_paid_cents": 37500,
        "stripe_payment_id": f"pi_view_{next(_serial)}",
    }
    defaults.update(overrides)
    return RegistrationFactory(**defaults)


def _page(client, registration: Registration) -> str:
    return client.get(
        reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
    ).content.decode()


def _cancel(client, registration: Registration):
    return client.post(reverse("classes:my_registration_cancel", kwargs={"token": registration.self_serve_token}))


def describe_self_cancel_confirm_copy():
    def it_says_the_refund_48_hours_or_more_ahead(client):
        html = _page(client, _signup(timedelta(days=3)))
        assert "You\\'ll be refunded $375.00." in html
        assert LATE not in html

    def it_says_a_late_cancel_is_not_refunded(client):
        html = _page(client, _signup(timedelta(hours=30)))
        assert LATE in html
        assert "refunded $" not in html

    def it_says_a_late_cancel_of_a_signup_paid_with_credit_is_not_refunded(client):
        html = _page(client, _signup(timedelta(hours=30), stripe_payment_id="", credit_cents=37500))
        assert LATE in html

    def it_says_nothing_about_money_on_an_unpaid_signup(client):
        html = _page(client, _signup(timedelta(hours=30), stripe_payment_id="", amount_paid_cents=6500))
        assert LATE not in html
        assert "refunded $" not in html
        assert "Cancel your registration? You can re-register if spots are still available." in html


def describe_line_under_the_cancel_button():
    def _line(html: str) -> str:
        start = html.find("data-self-cancel-refund>")
        return "" if start == -1 else html[start + len("data-self-cancel-refund>") : html.index("</div>", start)]

    def it_says_the_refund_48_hours_or_more_ahead(client):
        html = _page(client, _signup(timedelta(days=3)))
        assert _line(html) == "If you cancel, you'll be refunded $375.00."
        assert "handled by an admin" not in html

    def it_says_a_late_cancel_is_not_refunded(client):
        html = _page(client, _signup(timedelta(hours=30)))
        assert _line(html) == LATE
        assert "handled by an admin" not in html

    def it_says_nothing_on_an_unpaid_signup(client):
        html = _page(client, _signup(timedelta(hours=30), stripe_payment_id="", amount_paid_cents=6500))
        assert _line(html) == ""
        assert "handled by an admin" not in html

    def it_keeps_the_cancel_form_out_of_htmx_boost_so_the_dialog_decides(client):
        html = _page(client, _signup(timedelta(days=3)))
        assert 'hx-boost="false" data-self-cancel-form' in html


def describe_my_registration_cancel():
    def it_cancels_and_refunds_48_hours_or_more_ahead(client, mock_create, django_capture_on_commit_callbacks):
        registration = _signup(timedelta(days=3))

        with django_capture_on_commit_callbacks(execute=True):
            response = _cancel(client, registration)

        assert response.status_code == 302
        registration.refresh_from_db()
        assert registration.refunds.get().status == PaymentRefund.Status.SUCCEEDED
        assert registration.status == Registration.Status.REFUNDED
        notes = [str(m) for m in get_messages(response.wsgi_request)]
        assert notes == ["Your registration is cancelled. You'll be refunded $375.00."]

    def it_cancels_without_a_refund_inside_48_hours(client, mock_create):
        registration = _signup(timedelta(hours=30))

        response = _cancel(client, registration)

        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED
        assert not registration.refunds.exists()
        mock_create.assert_not_called()
        assert [str(m) for m in get_messages(response.wsgi_request)] == ["Your registration is cancelled."]

    def it_says_so_when_already_cancelled(client, mock_create):
        registration = _signup(timedelta(days=3), status=Registration.Status.CANCELLED)

        response = _cancel(client, registration)

        mock_create.assert_not_called()
        assert [str(m) for m in get_messages(response.wsgi_request)] == ["This registration is already cancelled."]

    def it_sends_a_get_back_to_the_page(client):
        registration = _signup(timedelta(days=3))
        response = client.get(
            reverse("classes:my_registration_cancel", kwargs={"token": registration.self_serve_token})
        )
        assert response.status_code == 302
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED


def _dates_changed(registration: Registration, *, after_signup: bool) -> Registration:
    """Stamp the class's last date change before or after this registration was made (#1740)."""
    shift = timedelta(hours=1) if after_signup else -timedelta(hours=1)
    ClassOffering.objects.filter(pk=registration.class_offering_id).update(
        dates_changed_at=registration.registered_at + shift
    )
    return Registration.objects.get(pk=registration.pk)


def describe_after_the_instructor_changes_the_dates():
    def _line(html: str) -> str:
        start = html.find("data-self-cancel-refund>")
        return "" if start == -1 else html[start + len("data-self-cancel-refund>") : html.index("</div>", start)]

    def it_offers_the_full_refund_10_hours_ahead_to_a_signup_made_before_the_change(client):
        registration = _dates_changed(_signup(timedelta(hours=10)), after_signup=True)
        html = _page(client, registration)
        assert _line(html) == "If you cancel, you'll be refunded $375.00."
        assert "You\\'ll be refunded $375.00." in html
        assert LATE not in html

    def it_says_a_signup_made_after_the_change_is_not_refunded_10_hours_ahead(client):
        registration = _dates_changed(_signup(timedelta(hours=10)), after_signup=False)
        html = _page(client, registration)
        assert _line(html) == LATE
        assert "refunded $" not in html

    def it_tells_a_gifted_seat_the_buyer_gets_the_refund_because_the_dates_changed(client):
        registration = _dates_changed(_signup(timedelta(hours=10)), after_signup=True)
        RegistrationGift.objects.create(
            registration=registration, buyer_first_name="Tamsin", buyer_last_name="Lee", buyer_email="t@example.com"
        )
        html = _page(client, Registration.objects.get(pk=registration.pk))
        assert _line(html) == "If you cancel, the full price goes back to whoever gifted your seat."
        assert "Cancel your registration? If you cancel, the full price goes back to whoever gifted your seat." in html
        assert "48 hours" not in html

    def it_cancels_and_refunds_10_hours_ahead_after_the_change(client, mock_create, django_capture_on_commit_callbacks):
        registration = _dates_changed(_signup(timedelta(hours=10)), after_signup=True)
        with django_capture_on_commit_callbacks(execute=True):
            resp = _cancel(client, registration)
        assert resp.status_code == 302
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED
        assert registration.refunds.get().status == PaymentRefund.Status.SUCCEEDED
