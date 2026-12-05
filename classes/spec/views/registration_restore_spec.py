"""BDD specs for Restore on a roster row (#1450): who sees it, what it asks, what it says.

Restore uses Move's gate: actual admins, or the class's own instructor. A guild lead who can
otherwise manage the roster does not get it.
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
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    ClassSessionFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import ClassOffering, Registration
from tests.membership.factories import GuildFactory

pytestmark = pytest.mark.django_db

_serial = count(1)


@pytest.fixture(autouse=True)
def subscribe():
    with patch("classes.services.mailchimp_subscribe.subscribe_registration") as mocked:
        yield mocked


def _class(**overrides: Any) -> ClassOffering:
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, **overrides)
    starts = timezone.now() + timedelta(days=5)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


def _cancelled(offering: ClassOffering, **overrides: Any) -> Registration:
    defaults: dict[str, Any] = {
        "class_offering": offering,
        "status": Registration.Status.CANCELLED,
        "first_name": "Rae",
        "email": f"rae-{next(_serial)}@example.com",
    }
    defaults.update(overrides)
    return RegistrationFactory(**defaults)


def _paid_cancelled(offering: ClassOffering, **overrides: Any) -> Registration:
    overrides.setdefault("amount_paid_cents", 37500)
    overrides.setdefault("stripe_payment_id", f"pi_rv_{next(_serial)}")
    return _cancelled(offering, **overrides)


def _refunded(offering: ClassOffering) -> Registration:
    registration = _paid_cancelled(offering, status=Registration.Status.REFUNDED)
    PaymentRefund.objects.create(registration=registration, amount_cents=37500, status=PaymentRefund.Status.SUCCEEDED)
    return registration


def _login_instructor(client):
    n = next(_serial)
    user = UserFactory(username=f"rv-teacher-{n}@example.com")
    member = InstructorFactory(user=user, instructor_slug=f"rv-teacher-{n}")
    client.force_login(user)
    return member


def _login_guild_lead(client):
    user = UserFactory(username=f"rv-lead-{next(_serial)}@example.com")
    member = InstructorFactory(user=user, instructor_slug="")
    client.force_login(user)
    return GuildFactory(guild_lead=member)


def _restore(client, registration: Registration, **data: str):
    return client.post(reverse("classes:registration_restore", args=[registration.pk]), data)


def _notes(response) -> list[str]:
    return [str(m) for m in get_messages(response.wsgi_request)]


def _roster(client, offering: ClassOffering) -> str:
    url = reverse("classes:teach_class_registrations", args=[offering.pk])
    return client.get(f"{url}?show_cancelled=1").content.decode()


def describe_registration_restore_gate():
    def it_lets_the_classs_own_instructor_restore(client):
        mine = _login_instructor(client)
        registration = _paid_cancelled(_class(instructor=mine))

        response = _restore(client, registration)

        assert response.status_code == 302
        assert response["Location"] == reverse(
            "classes:teach_class_registrations", args=[registration.class_offering_id]
        )
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_rejects_an_instructor_of_another_class(client):
        _login_instructor(client)
        registration = _paid_cancelled(_class())
        assert _restore(client, registration).status_code == 403

    def it_rejects_a_guild_lead_who_can_otherwise_manage_the_roster(client):
        guild = _login_guild_lead(client)
        registration = _paid_cancelled(_class(category=CategoryFactory(guild=guild)))
        assert _restore(client, registration).status_code == 403
        registration.refresh_from_db()
        assert registration.status == Registration.Status.CANCELLED


def describe_registration_restore():
    def it_tells_staff_the_confirmation_is_on_its_way(admin_user, client):
        client.force_login(admin_user)
        response = _restore(client, _paid_cancelled(_class()))
        assert _notes(response) == ["Rae is back in the class. Their confirmation email is on its way."]

    def it_tells_staff_the_payment_link_amount(admin_user, client):
        client.force_login(admin_user)
        registration = _cancelled(_class(), amount_paid_cents=6500)

        response = _restore(client, registration, charge="payment_link")

        assert _notes(response) == ["Rae is back in the class. A payment link for $65.00 is on its way."]

    def it_restores_a_refunded_signup_with_no_charge(admin_user, client):
        client.force_login(admin_user)
        registration = _refunded(_class())

        _restore(client, registration, charge="no_charge")

        registration.refresh_from_db()
        assert registration.status == Registration.Status.CONFIRMED

    def it_asks_for_a_choice_it_needs(admin_user, client):
        client.force_login(admin_user)
        registration = _refunded(_class())

        response = _restore(client, registration)

        assert _notes(response) == ["Choose Send payment link or Confirm with no charge."]
        registration.refresh_from_db()
        assert registration.status == Registration.Status.REFUNDED

    def it_rejects_a_charge_it_does_not_know(admin_user, client):
        client.force_login(admin_user)
        registration = _refunded(_class())
        response = _restore(client, registration, charge="free_forever")
        assert _notes(response) == ["Choose Send payment link or Confirm with no charge."]

    def it_says_why_it_was_refused(admin_user, client):
        client.force_login(admin_user)
        offering = _class(capacity=1)
        RegistrationFactory(class_offering=offering, status=Registration.Status.CONFIRMED)
        registration = _paid_cancelled(offering)

        response = _restore(client, registration)

        assert _notes(response) == ["This class has no seat left."]


def describe_restore_in_the_row_menu():
    def it_offers_a_straight_restore_when_the_payment_stands(admin_user, client, menu_region):
        client.force_login(admin_user)
        registration = _paid_cancelled(_class())
        html = _roster(client, registration.class_offering)
        menu = menu_region(html, f"reg-row-{registration.pk}")
        assert f"$dispatch('open-confirm', 'restore-reg-{registration.pk}')\">Restore</button>" in menu
        assert reverse("classes:registration_restore", args=[registration.pk]) in html
        assert "with their payment as it is, and they're emailed their confirmation." in html

    def it_offers_the_choice_after_a_refund(admin_user, client, menu_region):
        client.force_login(admin_user)
        registration = _refunded(_class())
        html = _roster(client, registration.class_offering)
        menu = menu_region(html, f"reg-row-{registration.pk}")
        assert f"$dispatch('open-modal', 'restore-reg-{registration.pk}')\">Restore</button>" in menu
        assert f'data-restore-choice="{registration.pk}"' in html
        assert "Rae was refunded $375.00." in html
        assert 'value="payment_link"' in html
        assert 'value="no_charge"' in html

    def it_says_a_never_paid_signup_never_paid(admin_user, client):
        client.force_login(admin_user)
        registration = _cancelled(_class(), amount_paid_cents=6500)
        assert "Rae never paid for this signup." in _roster(client, registration.class_offering)

    def it_is_not_offered_on_a_live_row(admin_user, client, menu_region):
        client.force_login(admin_user)
        registration = _paid_cancelled(_class(), status=Registration.Status.CONFIRMED)
        menu = menu_region(_roster(client, registration.class_offering), f"reg-row-{registration.pk}")
        assert ">Restore</button>" not in menu

    def it_is_not_offered_on_an_eventbrite_ticket(admin_user, client, menu_region):
        client.force_login(admin_user)
        registration = _cancelled(_class(), source=Registration.Source.EVENTBRITE)
        menu = menu_region(_roster(client, registration.class_offering), f"reg-row-{registration.pk}")
        assert ">Restore</button>" not in menu

    def it_is_offered_to_the_classs_own_instructor(client, menu_region):
        mine = _login_instructor(client)
        registration = _paid_cancelled(_class(instructor=mine))
        menu = menu_region(_roster(client, registration.class_offering), f"reg-row-{registration.pk}")
        assert ">Restore</button>" in menu
