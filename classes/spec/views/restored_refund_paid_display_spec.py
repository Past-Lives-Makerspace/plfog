"""BDD specs: a refunded registration restored with no charge never reads as paid (#1450).

Restore with Confirm with no charge puts a fully refunded signup back to CONFIRMED with its gross
``amount_paid_cents`` untouched. Every screen, export and total shows what it actually kept.
"""

from __future__ import annotations

import csv
import io
from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from billing.models import PaymentRefund
from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory, UserFactory
from classes.models import ClassOffering, Registration

pytestmark = pytest.mark.django_db

_serial = count(1)


@pytest.fixture(autouse=True)
def subscribe():
    with patch("classes.services.mailchimp_subscribe.subscribe_registration"):
        yield


def _restored_free(email: str = "", **overrides: Any) -> Registration:
    """A $375 signup refunded in full, then restored by staff with Confirm with no charge."""
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, title="Raku Night")
    starts = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    registration = RegistrationFactory(
        class_offering=offering,
        status=Registration.Status.REFUNDED,
        first_name="Rae",
        email=email or f"restored-{next(_serial)}@example.com",
        amount_paid_cents=37500,
        stripe_payment_id=f"pi_net_{next(_serial)}",
        confirmed_at=timezone.now(),
        **overrides,
    )
    PaymentRefund.objects.create(registration=registration, amount_cents=37500, status=PaymentRefund.Status.SUCCEEDED)
    registration.restore(actor=None, charge=Registration.RestoreCharge.NO_CHARGE)
    assert registration.status == Registration.Status.CONFIRMED
    return registration


def describe_net_paid_cents():
    def it_is_zero_after_a_full_refund_even_once_confirmed_again():
        assert _restored_free().net_paid_cents == 0

    def it_is_what_is_left_after_a_partial_refund():
        registration = RegistrationFactory(status=Registration.Status.CONFIRMED, amount_paid_cents=5000)
        PaymentRefund.objects.create(
            registration=registration, amount_cents=1500, status=PaymentRefund.Status.SUCCEEDED
        )
        PaymentRefund.objects.create(registration=registration, amount_cents=900, status=PaymentRefund.Status.FAILED)
        assert registration.net_paid_cents == 3500

    def it_totals_net_of_refunds_in_one_query(django_assert_num_queries):
        restored = _restored_free()
        RegistrationFactory(
            class_offering=restored.class_offering, status=Registration.Status.CONFIRMED, amount_paid_cents=5000
        )
        confirmed = Registration.objects.filter(status=Registration.Status.CONFIRMED)
        with django_assert_num_queries(1):
            assert confirmed.net_paid_cents_total() == 5000

    def it_totals_zero_for_no_rows():
        assert Registration.objects.none().net_paid_cents_total() == 0


def describe_where_it_shows():
    def it_shows_zero_and_the_refunded_badge_on_the_roster(admin_user, client):
        client.force_login(admin_user)
        registration = _restored_free()
        url = reverse("classes:teach_class_registrations", args=[registration.class_offering_id])
        html = client.get(url).content.decode()
        row = html[html.index(f'id="reg-row-{registration.pk}"') :]
        row = row[: row.index("</tr>")]
        assert "$375.00" not in row
        assert "$0.00" in row
        assert 'data-roster-flag="refunded">Refunded</span>' in row

    def it_says_refunded_not_paid_on_the_registrants_page(client):
        registration = _restored_free()
        html = client.get(
            reverse("classes:my_registration", kwargs={"token": registration.self_serve_token})
        ).content.decode()
        assert "paid $375" not in html
        assert "Confirmed · refunded" in html

    def it_shows_zero_on_the_admin_registrations_list(admin_user, client):
        client.force_login(admin_user)
        registration = _restored_free()
        html = client.get(reverse("classes:admin_registrations")).content.decode()
        row = html[html.index(registration.order_number) :]
        row = row[: row.index("</tr>")]
        assert "$375.00" not in row
        assert "$0.00" in row

    def it_shows_the_refund_on_the_registration_detail(admin_user, client):
        client.force_login(admin_user)
        registration = _restored_free()
        html = client.get(reverse("classes:admin_registration_detail", args=[registration.pk])).content.decode()
        assert "<td>$0.00 <span" in html
        assert "$375.00 refunded</span>" in html

    def it_leaves_refunded_money_out_of_the_overviews_collected(admin_user, client):
        client.force_login(admin_user)
        restored = _restored_free()
        RegistrationFactory(
            class_offering=restored.class_offering, status=Registration.Status.CONFIRMED, amount_paid_cents=5000
        )
        response = client.get(reverse("classes:admin_overview"))
        assert response.context["stats"]["collected"] == 5000

    def it_exports_what_was_kept(admin_user, client):
        client.force_login(admin_user)
        registration = _restored_free()
        response = client.get(reverse("classes:admin_registrations_export"))
        rows = list(csv.reader(io.StringIO(b"".join(response.streaming_content).decode())))
        header, *body = rows
        line = next(r for r in body if r[0] == registration.order_number)
        assert line[header.index("Amount Paid")] == "0.00"

    def it_shows_the_kept_amount_on_the_receipts_tab(settings):
        settings.PUBLIC_HOSTS = ["book.pastlives.space"]
        settings.ALLOWED_HOSTS = ["book.pastlives.space", "members.pastlives.space"]
        book_client = Client(HTTP_HOST="book.pastlives.space")
        user = UserFactory(username="receipts-net@example.com", email="receipts-net@example.com")
        _restored_free(email="receipts-net@example.com")
        book_client.force_login(user)
        response = book_client.get("/account/receipts/")
        assert response.status_code == 200
        assert [reg.net_paid_cents for reg in response.context["receipts"]] == [0]
        assert "$375.00" not in response.content.decode()
