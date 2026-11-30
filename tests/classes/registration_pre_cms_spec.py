"""#1003: which signups the old class site took, told apart by their import marker, per signup."""

from __future__ import annotations

import pytest

from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import LEGACY_SIGNUP_SOURCE, CmsActivity, Registration

pytestmark = pytest.mark.django_db


def _imported(registration: Registration, **payload: str) -> None:
    """The ``registration_created`` row the old class site's signup import wrote for ``registration``."""
    CmsActivity.objects.create(
        kind=CmsActivity.Kind.REGISTRATION_CREATED,
        registration=registration,
        payload={"source": LEGACY_SIGNUP_SOURCE, "legacy_signup_uuid": "old-signup-1", **payload},
    )


def describe_with_pre_cms():
    def it_marks_a_signup_the_import_stamped():
        reg = RegistrationFactory(stripe_payment_id="pi_old_account")
        _imported(reg)
        assert Registration.objects.with_pre_cms().get(pk=reg.pk).is_pre_cms is True

    def it_leaves_a_plfog_checkout_signup_unmarked_even_with_a_payment_intent():
        reg = RegistrationFactory(stripe_payment_id="pi_plfog")
        assert Registration.objects.with_pre_cms().get(pk=reg.pk).is_pre_cms is False

    def it_draws_the_line_per_signup_on_an_imported_class():
        offering = ClassOfferingFactory(legacy_cms_id="42")
        old = RegistrationFactory(class_offering=offering)
        new = RegistrationFactory(class_offering=offering)
        _imported(old)
        assert list(Registration.objects.pre_cms()) == [old]
        assert list(Registration.objects.without_pre_cms()) == [new]

    def it_needs_the_old_signup_id_in_the_payload():
        reg = RegistrationFactory()
        CmsActivity.objects.create(
            kind=CmsActivity.Kind.REGISTRATION_CREATED, registration=reg, payload={"source": LEGACY_SIGNUP_SOURCE}
        )
        assert not Registration.objects.pre_cms().exists()

    def it_needs_the_old_site_as_the_source():
        reg = RegistrationFactory()
        CmsActivity.objects.create(
            kind=CmsActivity.Kind.REGISTRATION_CREATED,
            registration=reg,
            payload={"source": "portal", "legacy_signup_uuid": "old-signup-1"},
        )
        assert not Registration.objects.pre_cms().exists()

    def it_needs_the_registration_created_kind():
        reg = RegistrationFactory()
        CmsActivity.objects.create(
            kind=CmsActivity.Kind.REGISTRATION_CONFIRMED,
            registration=reg,
            payload={"source": LEGACY_SIGNUP_SOURCE, "legacy_signup_uuid": "old-signup-1"},
        )
        assert not Registration.objects.pre_cms().exists()
