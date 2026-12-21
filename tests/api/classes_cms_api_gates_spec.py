"""BDD specs for who may call the Class Type, discount code, sale and registrations routes (#1796).

Every one answers an admin token only, reads included: no token is a 401, any other token a 403, and a
Former, Suspended or Guest account is refused even when it holds the admin role. A refused call changes
nothing. No public route carries a registrant's details.
"""

from __future__ import annotations

from typing import Any

import pytest
from django.contrib.auth import get_user_model
from django.db.models.signals import post_save
from factory.django import mute_signals
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from api.permissions import LOCKED_OUT
from classes.factories import (
    CategoryFactory,
    ClassOfferingFactory,
    DiscountCodeFactory,
    InstructorFactory,
    RegistrationFactory,
    UserFactory,
)
from classes.models import Category, ClassOffering, DiscountCode, Registration
from membership.models import Member
from tests.membership.factories import GuildFactory, MemberFactory

pytestmark = pytest.mark.django_db

User = get_user_model()
MANAGE = "/api/v1/classes/manage/"
EMAIL = "robin@example.com"


def _client(user: Any) -> APIClient:
    token, _ = Token.objects.get_or_create(user=user)
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


def _with_user(member: Member, prefix: str) -> Member:
    with mute_signals(post_save):
        user = User.objects.create(username=f"{prefix}_{member.pk}", email=f"{prefix}_{member.pk}@test.invalid")
    Member.objects.filter(pk=member.pk).update(user=user)
    member.user = user
    return member


@pytest.fixture
def teacher() -> Member:
    return InstructorFactory(user=UserFactory(username="teacher-1796@example.com", email="teacher-1796@example.com"))


@pytest.fixture
def world(teacher: Member) -> dict[str, Any]:
    category = CategoryFactory(name="Woodworking", slug="woodworking")
    offering = ClassOfferingFactory(
        title="Spoon Carving",
        category=category,
        instructor=teacher,
        price_cents=9500,
        status=ClassOffering.Status.PUBLISHED,
    )
    code = DiscountCodeFactory(code="SPRING20", is_approved=False)
    RegistrationFactory(class_offering=offering, email=EMAIL, status=Registration.Status.CONFIRMED)
    return {"category": category, "offering": offering, "code": code}


@pytest.fixture
def routes(world: dict[str, Any]) -> list[tuple[str, str, Any]]:
    category = f"{MANAGE}categories/{world['category'].pk}/"
    code = f"{MANAGE}discount-codes/{world['code'].pk}/"
    offering = f"{MANAGE}{world['offering'].pk}/"
    return [
        ("get", f"{MANAGE}categories/", {}),
        ("post", f"{MANAGE}categories/", {"name": "Glass", "slug": "glass"}),
        ("get", category, {}),
        ("patch", category, {"name": "Renamed"}),
        ("delete", category, {}),
        ("put", f"{category}hero/", {}),
        ("patch", f"{category}hero/", {"hero_crop": {"x": 0, "y": 0, "w": 5, "h": 5}}),
        ("delete", f"{category}hero/", {}),
        ("get", f"{MANAGE}discount-codes/", {}),
        ("post", f"{MANAGE}discount-codes/", {"code": "NEW", "discount_pct": 10}),
        ("get", code, {}),
        ("patch", code, {"is_active": False}),
        ("delete", code, {}),
        ("post", f"{code}approve/", {}),
        ("get", f"{offering}sale/", {}),
        ("put", f"{offering}sale/", {"sale_percent": 20}),
        ("delete", f"{offering}sale/", {}),
        ("get", f"{offering}registrations/", {}),
        ("get", f"{offering}registrations/?status=waitlisted", {}),
    ]


def _unchanged(world: dict[str, Any]) -> None:
    category = Category.objects.get(pk=world["category"].pk)
    assert category.name == "Woodworking"
    assert not Category.objects.filter(slug="glass").exists()
    code = DiscountCode.objects.get(pk=world["code"].pk)
    assert (code.is_approved, code.is_active) == (False, True)
    assert not DiscountCode.objects.filter(code="NEW").exists()
    assert ClassOffering.objects.get(pk=world["offering"].pk).sale_enabled is False


def _call(client: APIClient, method: str, url: str, body: Any) -> Any:
    return getattr(client, method)(url, body, format="json")


def describe_who_may_call():
    def it_asks_a_visitor_with_no_token_to_sign_in(routes: list[tuple[str, str, Any]], world: dict[str, Any]):
        for method, url, body in routes:
            response = _call(APIClient(), method, url, body)
            assert response.status_code == 401, (method, url)
            assert EMAIL not in response.content.decode()
        _unchanged(world)

    @pytest.mark.parametrize("role", ["member", "instructor", "guild_lead"])
    def it_refuses_every_token_but_an_admins(
        role: str, routes: list[tuple[str, str, Any]], world: dict[str, Any], teacher: Member
    ):
        member = _with_user(MemberFactory(), role)
        if role == "instructor":
            # The class's own instructor, who reads its roster and sets its sale in the portal: not here.
            member = teacher
        if role == "guild_lead":
            guild = GuildFactory(name="Wood Guild", guild_lead=member)
            Category.objects.filter(pk=world["category"].pk).update(guild=guild)
        client = _client(member.user)

        for method, url, body in routes:
            response = _call(client, method, url, body)
            assert response.status_code == 403, (method, url)
            assert EMAIL not in response.content.decode()
        _unchanged(world)

    @pytest.mark.parametrize("status", [Member.Status.FORMER, Member.Status.SUSPENDED, Member.Status.GUEST])
    def it_refuses_a_locked_out_admin_reads_included(
        admin_member: Member, routes: list[tuple[str, str, Any]], world: dict[str, Any], status: str
    ):
        Member.objects.filter(pk=admin_member.pk).update(status=status)
        client = _client(User.objects.get(pk=admin_member.user.pk))

        for method, url, body in routes:
            response = _call(client, method, url, body)
            assert response.status_code == 403, (method, url)
            assert response.json() == {"detail": LOCKED_OUT.format(status=status)}, (method, url)
        _unchanged(world)

    def it_lets_a_superuser_with_no_member_in(routes: list[tuple[str, str, Any]]):
        with mute_signals(post_save):
            root = User.objects.create(username="root-1796", is_superuser=True)

        for method, url, _body in routes:
            if method == "get":
                assert _client(root).get(url).status_code == 200, url


def describe_public_routes():
    def it_never_carries_a_registrants_details(world: dict[str, Any]):
        offering: ClassOffering = world["offering"]
        public = APIClient()

        for url in ("/api/v1/classes/", "/api/v1/classes/categories/", f"/api/v1/classes/{offering.slug}/"):
            assert EMAIL not in public.get(url).content.decode(), url
