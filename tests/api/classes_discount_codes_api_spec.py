"""BDD specs for discount codes through the API: ``/api/v1/classes/manage/discount-codes/`` (#1796).

An admin token lists, makes, changes, approves and deletes discount codes with the admin Discount Codes
screen's own form and ``DiscountCode.approve``, so the API refuses what the screen refuses, with its
words, and a code made here starts unapproved as the screen's does. Who may call these is in
``classes_cms_api_gates_spec.py``.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest
from django.test import Client
from django.urls import reverse
from rest_framework.test import APIClient

from classes.authoring_api import NO_APPROVAL_AUTHORITY, NO_SUCH_CLASS, NOT_WRITABLE, SCOPE_SET_ON_CREATE, WHOLE_CENTS
from classes.factories import ClassOfferingFactory, DiscountCodeFactory, InstructorFactory, RegistrationFactory
from classes.forms import BOTH_DISCOUNTS_MESSAGE, DiscountCodeForm
from classes.models import DiscountCode, Registration
from classes.serializers import MAX_ID
from membership.models import Member

pytestmark = pytest.mark.django_db

LIST = "/api/v1/classes/manage/discount-codes/"
NO_DISCOUNT = "Set either a percent OR a fixed-cents discount."
PERCENT_RANGE = "Percent off must be from 1 to 100."


def _one(code: DiscountCode) -> str:
    return f"{LIST}{code.pk}/"


@pytest.fixture
def portal(admin_member: Member) -> Client:
    """The same admin, signed in to the portal."""
    client = Client()
    client.force_login(admin_member.user)
    return client


def _screen_errors(data: dict[str, Any]) -> Any:
    """What the admin screen's form says about ``data``, as the page posts it."""
    form = DiscountCodeForm(data, offers_members_only=True)
    assert not form.is_valid()
    return form.errors


def describe_listing():
    def it_lists_every_code_by_code_unapproved_and_switched_off_ones_included(admin_client: APIClient):
        DiscountCodeFactory(code="ZEBRA", is_active=False)
        DiscountCodeFactory(code="APPLE", is_approved=False)

        response = admin_client.get(LIST)

        assert response.status_code == 200
        assert [row["code"] for row in response.json()["results"]] == ["APPLE", "ZEBRA"]

    def it_reads_one_with_where_it_works(admin_client: APIClient):
        offering = ClassOfferingFactory()
        teacher = InstructorFactory()
        on_class = DiscountCodeFactory(code="ONECLASS", class_offering=offering)
        on_teacher = DiscountCodeFactory(
            code="TEACHER", instructor=teacher, discount_pct=None, discount_fixed_cents=500
        )

        one = admin_client.get(_one(on_class)).json()
        other = admin_client.get(_one(on_teacher)).json()

        assert (one["scope"], one["class_offering"], one["instructor"]) == ("class", offering.pk, None)
        assert (other["scope"], other["instructor"], other["discount_fixed_cents"]) == ("instructor", teacher.pk, 500)
        assert set(one) == {
            "id",
            "code",
            "description",
            "discount_pct",
            "discount_fixed_cents",
            "valid_from",
            "valid_until",
            "max_uses",
            "use_count",
            "is_active",
            "is_approved",
            "members_only",
            "auto_apply",
            "is_personal",
            "scope",
            "class_offering",
            "instructor",
            "created_at",
        }

    def it_answers_404_for_no_such_code(admin_client: APIClient):
        assert admin_client.get(f"{LIST}987654/").status_code == 404
        assert admin_client.post(f"{LIST}987654/approve/").status_code == 404


def describe_creating():
    def it_makes_an_unapproved_code_as_the_admin_screen_does(
        admin_client: APIClient, portal: Client, admin_member: Member
    ):
        fields = {"discount_pct": 20, "valid_until": "2027-03-31", "max_uses": 50, "description": "Spring flyer"}
        portal.post(reverse("classes:admin_discount_code_create"), {**fields, "code": "screen20", "is_active": "on"})

        response = admin_client.post(LIST, {**fields, "code": "spring20"}, format="json")

        assert response.status_code == 201
        made = DiscountCode.objects.get(code="SPRING20")
        screen = DiscountCode.objects.get(code="SCREEN20")
        compared = ("discount_pct", "valid_until", "max_uses", "description", "is_active", "is_approved")
        assert [getattr(made, name) for name in compared] == [getattr(screen, name) for name in compared]
        assert made.is_approved is False
        assert made.created_by_id == screen.created_by_id == admin_member.user.pk
        assert made.scope == DiscountCode.Scope.EVERYWHERE
        assert made.valid_until == date(2027, 3, 31)
        assert response.json()["code"] == "SPRING20"

    def it_takes_a_dollar_amount_in_whole_cents(admin_client: APIClient):
        response = admin_client.post(LIST, {"code": "TENOFF", "discount_fixed_cents": 1050}, format="json")

        assert response.status_code == 201
        assert DiscountCode.objects.get(code="TENOFF").discount_fixed_cents == 1050

    def it_makes_a_code_for_one_class(admin_client: APIClient):
        offering = ClassOfferingFactory()

        response = admin_client.post(
            LIST, {"code": "ONECLASS", "discount_pct": 10, "class_offering": offering.pk}, format="json"
        )

        assert response.status_code == 201
        code = DiscountCode.objects.get(code="ONECLASS")
        assert code.class_offering_id == offering.pk
        assert response.json()["scope"] == "class"

    def it_makes_a_code_that_works_everywhere_for_a_null_class(admin_client: APIClient):
        response = admin_client.post(LIST, {"code": "ALL", "discount_pct": 10, "class_offering": None}, format="json")

        assert response.status_code == 201
        assert response.json()["scope"] == "everywhere"

    def it_refuses_a_class_that_does_not_exist_rather_than_working_everywhere(admin_client: APIClient):
        response = admin_client.post(
            LIST, {"code": "GHOST", "discount_pct": 10, "class_offering": 987654}, format="json"
        )

        assert response.status_code == 400
        assert response.json() == {"class_offering": [NO_SUCH_CLASS.format(pk=987654)]}
        assert not DiscountCode.objects.exists()

    @pytest.mark.parametrize("pk", [0, -1, MAX_ID + 1, 2**70])
    def it_refuses_a_class_id_no_row_can_have(admin_client: APIClient, pk: int):
        response = admin_client.post(LIST, {"code": "GHOST", "discount_pct": 10, "class_offering": pk}, format="json")

        assert response.status_code == 400
        assert list(response.json()) == ["class_offering"]

    def it_sets_members_only_as_the_admin_screen_does(admin_client: APIClient):
        response = admin_client.post(LIST, {"code": "MEMBERS", "discount_pct": 10, "members_only": True}, format="json")

        assert response.status_code == 201
        assert DiscountCode.objects.get(code="MEMBERS").members_only is True

    @pytest.mark.parametrize(
        ("body", "field", "screen"),
        [
            ({"code": "NONE"}, "non_field_errors", {"code": "NONE"}),
            ({"discount_pct": 10}, "code", {"discount_pct": "10"}),
            ({"code": "HUGE", "discount_pct": 150}, "discount_pct", {"code": "HUGE", "discount_pct": "150"}),
            ({"code": "ZERO", "discount_pct": 0}, "discount_pct", {"code": "ZERO", "discount_pct": "0"}),
            ({"code": "NEG", "discount_pct": -5}, "discount_pct", {"code": "NEG", "discount_pct": "-5"}),
            (
                {"code": "NEGFIX", "discount_fixed_cents": -500},
                "discount_fixed_cents",
                {"code": "NEGFIX", "discount_fixed_cents": "-5.00"},
            ),
            (
                {"code": "BIGFIX", "discount_fixed_cents": 2**40},
                "discount_fixed_cents",
                {"code": "BIGFIX", "discount_fixed_cents": str(2**40 / 100)},
            ),
            ({"code": "USES", "discount_pct": 10, "max_uses": -1}, "max_uses", {"code": "USES", "max_uses": "-1"}),
        ],
    )
    def it_refuses_what_the_screen_refuses_with_its_message(
        admin_client: APIClient, body: dict[str, Any], field: str, screen: dict[str, str]
    ):
        expected = _screen_errors({"is_active": "on", **screen})
        screen_field = "__all__" if field == "non_field_errors" else field

        response = admin_client.post(LIST, body, format="json")

        assert response.status_code == 400
        assert response.json()[field] == [message for message in expected[screen_field] if "Constraint" not in message]
        assert not DiscountCode.objects.exists()

    def it_refuses_a_percent_over_100_on_the_admin_screen_too(portal: Client):
        response = portal.post(
            reverse("classes:admin_discount_code_create"), {"code": "HUGE", "discount_pct": "150", "is_active": "on"}
        )

        assert response.status_code == 200
        assert PERCENT_RANGE in response.content.decode()
        assert not DiscountCode.objects.exists()

    def it_refuses_a_code_already_taken_in_any_case(admin_client: APIClient):
        DiscountCodeFactory(code="SPRING20")

        response = admin_client.post(LIST, {"code": "spring20", "discount_pct": 10}, format="json")

        assert response.status_code == 400
        assert response.json() == {"code": ["That code is already taken. Pick another."]}

    @pytest.mark.parametrize("amount", ["15.00", 15.5, True])
    def it_refuses_an_amount_that_is_not_whole_cents(admin_client: APIClient, amount: Any):
        response = admin_client.post(LIST, {"code": "ODD", "discount_fixed_cents": amount}, format="json")

        assert response.status_code == 400
        assert response.json() == {"discount_fixed_cents": [WHOLE_CENTS]}

    @pytest.mark.parametrize(
        "body",
        [
            {"code": "X", "discount_pct": "twenty"},
            {"code": "X", "discount_pct": 10, "valid_until": "next week"},
            {"code": "X", "discount_pct": 10, "is_active": "maybe"},
            {"code": None, "discount_pct": 10},
        ],
    )
    def it_refuses_a_value_of_the_wrong_json_type(admin_client: APIClient, body: dict[str, Any]):
        response = admin_client.post(LIST, body, format="json")

        assert response.status_code == 400
        assert not DiscountCode.objects.exists()

    @pytest.mark.parametrize("field", ["is_approved", "auto_apply", "use_count", "instructor", "created_by"])
    def it_refuses_a_field_the_screen_does_not_have(admin_client: APIClient, field: str):
        response = admin_client.post(LIST, {"code": "X", "discount_pct": 10, field: True}, format="json")

        assert response.status_code == 400
        assert response.json() == {field: [NOT_WRITABLE]}


def describe_changing():
    def it_changes_only_the_fields_sent(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20", discount_pct=20, max_uses=50, description="Flyer")

        response = admin_client.patch(_one(code), {"is_active": False}, format="json")

        assert response.status_code == 200
        code.refresh_from_db()
        assert (code.is_active, code.discount_pct, code.max_uses, code.description) == (False, 20, 50, "Flyer")
        assert code.is_approved is True

    def it_moves_a_percent_code_to_a_dollar_amount(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20", discount_pct=20)

        response = admin_client.patch(_one(code), {"discount_pct": None, "discount_fixed_cents": 1500}, format="json")

        assert response.status_code == 200
        code.refresh_from_db()
        assert (code.discount_pct, code.discount_fixed_cents) == (None, 1500)

    def it_keeps_a_saved_dollar_amount_when_other_fields_change(admin_client: APIClient):
        code = DiscountCodeFactory(code="TENOFF", discount_pct=None, discount_fixed_cents=1050)

        admin_client.patch(_one(code), {"description": "Kept"}, format="json")

        code.refresh_from_db()
        assert code.discount_fixed_cents == 1050

    def it_keeps_where_a_code_works(admin_client: APIClient):
        offering = ClassOfferingFactory()
        code = DiscountCodeFactory(code="ONECLASS", class_offering=offering)

        response = admin_client.patch(_one(code), {"class_offering": None}, format="json")

        assert response.status_code == 400
        assert response.json() == {"class_offering": [SCOPE_SET_ON_CREATE]}
        code.refresh_from_db()
        assert code.class_offering_id == offering.pk

    def it_refuses_what_the_screen_refuses(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20", discount_pct=20)

        response = admin_client.patch(_one(code), {"discount_pct": None}, format="json")

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": [NO_DISCOUNT]}
        code.refresh_from_db()
        assert code.discount_pct == 20


def describe_one_kind_of_discount():
    """A code holds a percent or a dollar amount, never both: checkout reads only the percent (``apply_to``)."""

    def it_switches_a_percent_code_to_a_dollar_amount_sent_alone(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING5", discount_pct=5)

        response = admin_client.patch(_one(code), {"discount_fixed_cents": 5000}, format="json")

        assert response.status_code == 200
        code.refresh_from_db()
        assert (code.discount_pct, code.discount_fixed_cents) == (None, 5000)
        assert code.apply_to(9500) == 4500

    def it_switches_a_dollar_code_to_a_percent_sent_alone(admin_client: APIClient):
        code = DiscountCodeFactory(code="FIFTY", discount_pct=None, discount_fixed_cents=5000)

        response = admin_client.patch(_one(code), {"discount_pct": 10}, format="json")

        assert response.status_code == 200
        code.refresh_from_db()
        assert (code.discount_pct, code.discount_fixed_cents) == (10, None)

    def it_clears_nothing_when_the_one_sent_is_null(admin_client: APIClient):
        code = DiscountCodeFactory(code="FIFTY", discount_pct=None, discount_fixed_cents=5000)

        response = admin_client.patch(_one(code), {"discount_pct": None}, format="json")

        assert response.status_code == 200
        code.refresh_from_db()
        assert code.discount_fixed_cents == 5000

    def it_refuses_both_in_one_edit_and_keeps_the_code_as_it_was(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING5", discount_pct=5)

        response = admin_client.patch(_one(code), {"discount_pct": 5, "discount_fixed_cents": 5000}, format="json")

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": [BOTH_DISCOUNTS_MESSAGE]}
        code.refresh_from_db()
        assert (code.discount_pct, code.discount_fixed_cents) == (5, None)

    def it_refuses_both_on_create(admin_client: APIClient):
        response = admin_client.post(
            LIST, {"code": "BOTH", "discount_pct": 5, "discount_fixed_cents": 5000}, format="json"
        )

        assert response.status_code == 400
        assert response.json() == {"non_field_errors": [BOTH_DISCOUNTS_MESSAGE]}
        assert not DiscountCode.objects.exists()

    def it_refuses_both_on_the_admin_screens_create_and_edit(portal: Client):
        both = {"code": "BOTH", "discount_pct": "5", "discount_fixed_cents": "50.00", "is_active": "on"}

        created = portal.post(reverse("classes:admin_discount_code_create"), both)
        code = DiscountCodeFactory(code="SPRING5", discount_pct=5)
        edited = portal.post(
            reverse("classes:admin_discount_code_edit", kwargs={"pk": code.pk}), {**both, "code": "SPRING5"}
        )

        for response in (created, edited):
            assert response.status_code == 200
            assert BOTH_DISCOUNTS_MESSAGE in response.content.decode()
        assert not DiscountCode.objects.filter(code="BOTH").exists()
        code.refresh_from_db()
        assert code.discount_fixed_cents is None


def describe_approving():
    def it_approves_a_code_as_the_screen_does(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20", is_approved=False)

        response = admin_client.post(f"{_one(code)}approve/")

        assert response.status_code == 200
        assert response.json()["is_approved"] is True
        code.refresh_from_db()
        assert code.is_approved is True
        assert code.is_currently_valid()

    def it_leaves_an_approved_code_approved(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20", is_approved=True)

        response = admin_client.post(f"{_one(code)}approve/")

        assert response.status_code == 200
        code.refresh_from_db()
        assert code.is_approved is True

    def it_refuses_an_invited_admin_who_may_not_approve(admin_client: APIClient, admin_member: Member):
        Member.objects.filter(pk=admin_member.pk).update(status=Member.Status.INVITED)
        code = DiscountCodeFactory(code="SPRING20", is_approved=False)

        response = admin_client.post(f"{_one(code)}approve/")

        assert response.status_code == 403
        assert response.json() == {"detail": NO_APPROVAL_AUTHORITY}
        code.refresh_from_db()
        assert code.is_approved is False


def describe_deleting():
    def it_deletes_a_code_and_leaves_what_registrations_paid(admin_client: APIClient):
        code = DiscountCodeFactory(code="SPRING20")
        registration = RegistrationFactory(
            discount_code=code, amount_paid_cents=7600, status=Registration.Status.CONFIRMED
        )

        response = admin_client.delete(_one(code))

        assert response.status_code == 204
        assert not DiscountCode.objects.filter(pk=code.pk).exists()
        registration.refresh_from_db()
        assert (registration.amount_paid_cents, registration.status) == (7600, Registration.Status.CONFIRMED)
