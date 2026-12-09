"""A registration records where the person came from (core.visit_source; Morlock, 2026-12-08)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone

from classes.factories import CategoryFactory, ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering, Registration

pytestmark = pytest.mark.django_db

_SIGN_UP = {
    "first_name": "Quill",
    "last_name": "Marbeck",
    "email": "quill@example.com",
    "liability_signature": "Quill Marbeck",
    "accepts_liability": "on",
}


def _run() -> ClassOffering:
    run = ClassOfferingFactory(
        slug="hand-embroidery-2026-12-12",
        title="Hand Embroidery 101",
        category=CategoryFactory(),
        status=ClassOffering.Status.PUBLISHED,
        price_cents=8500,
    )
    start = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=run, starts_at=start, ends_at=start + timedelta(hours=3))
    return run


@patch("billing.stripe_utils.create_class_checkout_session")
def it_records_the_tagged_link_the_person_arrived_by(mock_checkout, client):
    mock_checkout.return_value = {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
    run = _run()
    client.get(f"{run.public_path}?utm_source=craigslist&utm_medium=classified&utm_campaign=dec-catalog")

    client.post(run.register_path, data=_SIGN_UP)

    registration = Registration.objects.get(class_offering=run)
    assert (
        registration.came_from_source,
        registration.came_from_medium,
        registration.came_from_campaign,
        registration.came_from_site,
    ) == ("craigslist", "classified", "dec-catalog", "")


@patch("billing.stripe_utils.create_class_checkout_session")
def it_records_the_sending_site_for_an_untagged_visit(mock_checkout, client):
    mock_checkout.return_value = {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
    run = _run()
    client.get(run.public_path, HTTP_REFERER="https://www.reddit.com/r/portland/comments/x")

    client.post(run.register_path, data=_SIGN_UP)

    registration = Registration.objects.get(class_offering=run)
    assert (registration.came_from_source, registration.came_from_site) == ("", "reddit.com")
