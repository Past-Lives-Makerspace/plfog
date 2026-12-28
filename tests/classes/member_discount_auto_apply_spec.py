"""BDD specs for MEMBER10 applying itself at class checkout, and the buyer taking it off.

A signed in active member lands on Register with the Members only, auto apply code already in the
box, a notice that says so and a button that removes it. A price refresh carries the box as it
stands, so a removed code stays off; the POST charges what the box holds and nothing else.
"""

from __future__ import annotations

from datetime import timedelta
from importlib import import_module
from typing import Any

import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, DiscountCodeFactory
from classes.forms import RegistrationForm
from classes.models import ClassOffering, ClassSettings, DiscountCode
from membership.models import Member

pytestmark = pytest.mark.django_db

EMAIL = "buyer@example.com"
APPLIED = "Since you are a member, MEMBER10 has been applied to your checkout."
OFF = "Your member discount is off."


@pytest.fixture
def offering():
    offering = ClassOfferingFactory(status=ClassOffering.Status.PUBLISHED, price_cents=10000, capacity=4)
    starts = timezone.now() + timedelta(days=7)
    ClassSessionFactory(class_offering=offering, starts_at=starts, ends_at=starts + timedelta(hours=2))
    return offering


@pytest.fixture(autouse=True)
def member_code():
    return DiscountCodeFactory(
        code="MEMBER10", discount_pct=10, class_offering=None, members_only=True, auto_apply=True
    )


@pytest.fixture
def member_user():
    return _user(Member.Status.ACTIVE)


def _user(status: str):
    user = get_user_model().objects.create(username=EMAIL, email=EMAIL)
    Member.objects.filter(user=user).update(status=status)
    user.refresh_from_db()
    return user


def _form(offering, user, **kwargs: Any) -> RegistrationForm:
    return RegistrationForm(offering=offering, settings_obj=ClassSettings.load(), user=user, **kwargs)


def _post(code: str) -> dict[str, str]:
    return {
        "first_name": "Sam",
        "last_name": "Smith",
        "email": EMAIL,
        "discount_code": code,
        "liability_signature": "Sam Smith",
        "accepts_liability": "on",
    }


def describe_the_first_render():
    def it_applies_the_code_for_a_signed_in_active_member(offering, member_user, member_code):
        form = _form(offering, member_user)
        assert form["discount_code"].value() == "MEMBER10"
        assert form.member_discount == member_code
        assert form.quoted_price_cents() == 9000
        assert form.undiscounted_total_cents() == 10000
        assert form.member_discount_savings_cents == 1000
        assert form.removed_member_discount is None

    def it_applies_nothing_for_a_signed_out_buyer(offering):
        form = _form(offering, AnonymousUser())
        assert form.member_discount is None
        assert form.removed_member_discount is None
        assert form.quoted_price_cents() == 10000

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.GUEST, Member.Status.INVITED])
    def it_applies_nothing_for_a_member_who_is_not_active(offering, status):
        form = _form(offering, _user(status))
        assert form.member_discount is None
        assert form.removed_member_discount is None

    def it_counts_every_seat_in_the_order(offering, member_user):
        form = _form(offering, member_user, offers_seats=True, quote_seats=3)
        assert form.undiscounted_total_cents() == 30000
        assert form.member_discount_savings_cents == 3000

    def it_takes_the_member_code_off_the_sale_price_when_the_sale_allows_codes(member_user):
        offering = ClassOfferingFactory(
            price_cents=10000, sale_enabled=True, sale_percent=20, sale_allow_discount_codes=True
        )
        form = _form(offering, member_user)
        assert form.quoted_price_cents() == 7200
        assert form.undiscounted_total_cents() == 8000


def describe_when_it_does_not_apply():
    def it_leaves_a_waitlist_signup_alone(offering, member_user):
        form = _form(offering, member_user, is_waitlist=True)
        assert "discount_code" not in form.fields
        assert form.member_discount is None
        assert form.removed_member_discount is None

    def it_stays_off_a_sale_that_takes_no_codes(member_user):
        offering = ClassOfferingFactory(
            price_cents=10000, sale_enabled=True, sale_percent=20, sale_allow_discount_codes=False
        )
        form = _form(offering, member_user)
        assert form.member_discount is None
        assert form.quoted_price_cents() == 8000

    def it_stays_off_a_class_with_nothing_to_pay(member_user):
        form = _form(ClassOfferingFactory(price_cents=0), member_user)
        assert form.auto_applied_discount is None
        assert form.member_discount is None

    def it_never_applies_another_site_wide_code_by_itself(offering, member_user, member_code):
        DiscountCodeFactory(code="EVERYONE50", discount_pct=50, class_offering=None, auto_apply=True)
        assert _form(offering, member_user).auto_applied_discount == member_code
        assert _form(offering, AnonymousUser()).auto_applied_discount is None

    def it_gives_way_to_a_deeper_code_on_the_class(offering, member_user):
        deeper = DiscountCodeFactory(code="FORGE25", discount_pct=25, class_offering=offering, auto_apply=True)
        form = _form(offering, member_user)
        assert form.auto_applied_discount == deeper
        assert form.member_discount is None
        assert form.removed_member_discount is None

    def it_says_nothing_about_a_members_only_code_the_buyer_typed(offering, member_user):
        DiscountCodeFactory(code="TYPED20", discount_pct=20, class_offering=None, members_only=True)
        form = _form(offering, member_user, initial={"discount_code": "TYPED20"})
        assert form.quoted_price_cents() == 8000
        assert form.member_discount is None


def describe_taking_it_off():
    def it_stays_off_on_the_refresh_and_is_offered_back(offering, member_user, member_code):
        form = _form(offering, member_user, initial={"discount_code": ""})
        assert form.member_discount is None
        assert form.removed_member_discount == member_code
        assert form.quoted_price_cents() == 10000

    def it_does_not_offer_back_a_code_that_is_for_everyone(offering, member_user):
        DiscountCodeFactory(code="FORGE25", discount_pct=25, class_offering=offering, auto_apply=True)
        assert _form(offering, member_user, initial={"discount_code": ""}).removed_member_discount is None

    def it_charges_full_price_when_submitted_without_the_code(offering, member_user):
        form = _form(offering, member_user, data=_post(""))
        assert form.is_valid(), form.errors
        assert form.validated_discount is None
        assert form.compute_final_price_cents() == 10000

    def it_charges_the_member_price_when_submitted_with_it(offering, member_user, member_code):
        form = _form(offering, member_user, data=_post("MEMBER10"))
        assert form.is_valid(), form.errors
        assert form.validated_discount == member_code
        assert form.compute_final_price_cents() == 9000


def describe_the_register_page():
    def it_says_the_code_was_applied_and_how_to_remove_it(client, offering, member_user):
        client.force_login(member_user)
        body = client.get(offering.register_path).content.decode()
        assert APPLIED in body
        assert "You save $10.00." in body
        assert "press Remove Discount and you pay $100.00." in body
        assert 'value="MEMBER10"' in body

    def it_says_the_discount_is_off_after_a_removal(client, offering, member_user):
        client.force_login(member_user)
        body = client.get(offering.register_path, {"email": EMAIL, "discount_code": ""}).content.decode()
        assert APPLIED not in body
        assert OFF in body
        assert "Use My Discount" in body

    def it_shows_a_signed_out_buyer_no_notice(client, offering):
        body = client.get(offering.register_path).content.decode()
        assert "data-member-discount" not in body

    def it_opens_the_waitlist_page_for_a_member(client, offering, member_user):
        client.force_login(member_user)
        response = client.get(offering.register_path, {"waitlist": "1"})
        assert response.status_code == 200
        assert "data-member-discount" not in response.content.decode()


def describe_the_migration():
    migration = import_module("classes.migrations.0138_member10_auto_applies")

    def it_switches_on_member10_alone_and_back_off(member_code):
        DiscountCode.objects.filter(pk=member_code.pk).update(auto_apply=False)
        other = DiscountCodeFactory(code="OTHER10", class_offering=None, members_only=True)

        migration.forwards(apps, None)
        member_code.refresh_from_db()
        other.refresh_from_db()
        assert (member_code.auto_apply, other.auto_apply) == (True, False)

        migration.backwards(apps, None)
        member_code.refresh_from_db()
        assert member_code.auto_apply is False
