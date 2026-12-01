"""BDD specs for #421: a registration's email has one spelling, whatever capitals were typed.

``Registration.save`` lowercases a new or changed address, and
``ClassOffering.live_registration_for_email`` ignores case. A legacy row that migration 0114 kept
in its capitals (its lowercase twin holds a seat in the same class) must still save a status
change. The member link and the past students recipient list, already case-insensitive, still
agree with the seat layer.
"""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User

from classes.factories import ClassOfferingFactory, RegistrationFactory
from classes.models import ClassOffering, PastStudentOptOut, Registration
from classes.past_students import past_students
from membership.models import Member
from tests.membership.factories import MembershipPlanFactory

pytestmark = pytest.mark.django_db

_CONFIRMED = Registration.Status.CONFIRMED


def _legacy(offering: ClassOffering, email: str) -> Registration:
    """A confirmed row stored with capitals, as rows written before #421 are."""
    row = RegistrationFactory(class_offering=offering, email="placeholder@example.com", status=_CONFIRMED)
    Registration.objects.filter(pk=row.pk).update(email=email)
    row.refresh_from_db()
    return row


def describe_saving_a_registration_email():
    def it_stores_a_new_address_lowercased():
        row = RegistrationFactory(email=" Sam@Example.COM ")

        row.refresh_from_db()
        assert row.email == "sam@example.com"

    def it_lowercases_an_address_changed_on_an_existing_row():
        row = RegistrationFactory(email="sam@example.com")

        row.email = "New@Example.com"
        row.save()

        row.refresh_from_db()
        assert row.email == "new@example.com"

    def it_keeps_a_legacy_row_in_its_capitals_when_only_its_status_changes():
        offering = ClassOfferingFactory()
        RegistrationFactory(class_offering=offering, email="sam@example.com", status=_CONFIRMED)
        legacy = _legacy(offering, "Sam@Example.com")

        legacy.cancel(reason="Kept pair, decided by hand")

        legacy.refresh_from_db()
        assert (legacy.email, legacy.status) == ("Sam@Example.com", Registration.Status.CANCELLED)


def describe_live_registration_for_email():
    def it_finds_the_seat_whatever_capitals_are_typed():
        offering = ClassOfferingFactory()
        seat = RegistrationFactory(class_offering=offering, email="sam@example.com", status=_CONFIRMED)

        assert offering.live_registration_for_email(" SAM@Example.com ") == seat

    def it_finds_a_legacy_row_kept_in_its_capitals():
        offering = ClassOfferingFactory()
        legacy = _legacy(offering, "Lee@Example.com")

        assert offering.live_registration_for_email("lee@example.com") == legacy


def describe_the_case_insensitive_readers_still_agree():
    def it_links_a_capitalised_signup_to_the_member_at_the_lowercase_address():
        MembershipPlanFactory()
        user = User.objects.create_user(username="sam", email="sam@example.com")

        row = RegistrationFactory(email="Sam@Example.com")

        row.refresh_from_db()
        assert row.member == Member.objects.get(user=user)

    def it_leaves_a_capitalised_signup_out_of_a_past_students_send_the_lowercase_address_stopped():
        MembershipPlanFactory()
        teacher = User.objects.create_user(username="teacher", email="teacher@example.com").member
        offering = ClassOfferingFactory(instructor=teacher, image="", gallery=0)
        row = RegistrationFactory(class_offering=offering, member=None, email="Gail@Example.com", status=_CONFIRMED)
        assert past_students(teacher).addresses == [row.email]

        PastStudentOptOut.objects.record(instructor=teacher, email="gail@example.com")

        assert past_students(teacher).addresses == []
