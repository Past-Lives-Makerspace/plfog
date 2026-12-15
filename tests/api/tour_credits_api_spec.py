"""BDD specs for ``/api/v1/tour-credits/`` (#1711): an admin records a tour credit for a joiner no tour matched."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from billing.models import TourCredit
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

pytestmark = pytest.mark.django_db

URL = "/api/v1/tour-credits/"


def _tour() -> TourBooking:
    started = timezone.now() - timedelta(days=2)
    return TourBookingFactory(
        guide=make_guide(full_legal_name="Gale Guide"),
        starts_at=started,
        ends_at=started + timedelta(hours=1),
        status=TourBooking.Status.ATTENDED,
    )


def _joiner():
    return MemberFactory(full_legal_name="Juno Joiner", preferred_name="", join_date=None)


def describe_create():
    def it_records_the_guides_credit_for_an_admin(admin_client):
        tour, joiner = _tour(), _joiner()
        response = admin_client.post(URL, {"tour": tour.pk, "member": joiner.pk}, format="json")
        assert response.status_code == status.HTTP_201_CREATED
        credit = TourCredit.objects.get()
        assert response.json()["id"] == credit.pk
        assert (response.json()["earner"], response.json()["new_member"], response.json()["tour"]) == (
            tour.guide_id,
            joiner.pk,
            tour.pk,
        )
        assert response.json()["origin"] == "admin"

    def it_answers_a_refusal_with_a_400_naming_the_rule(admin_client):
        tour, joiner = _tour(), _joiner()
        admin_client.post(URL, {"tour": tour.pk, "member": joiner.pk}, format="json")
        response = admin_client.post(URL, {"tour": tour.pk, "member": joiner.pk}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json() == {"detail": "Juno Joiner already has a tour credit."}
        assert TourCredit.objects.count() == 1

    def it_answers_an_unknown_tour_with_a_400(admin_client):
        response = admin_client.post(URL, {"tour": 999999, "member": _joiner().pk}, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "tour" in response.json()

    def it_refuses_a_member(member_client):
        response = member_client.post(URL, {"tour": _tour().pk, "member": _joiner().pk}, format="json")
        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert not TourCredit.objects.exists()

    def it_refuses_no_token(api_client):
        response = api_client.post(URL, {"tour": _tour().pk, "member": _joiner().pk}, format="json")
        assert response.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
