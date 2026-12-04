"""Member Directory: skill chips come from one prefetch, so the page costs the same for 3 members or 30 (#1436)."""

from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from membership.models import Member, Skill
from tests.membership.factories import MemberFactory, MembershipPlanFactory, MemberSkillFactory, SkillFactory

pytestmark = pytest.mark.django_db

_DIRECTORY = reverse("hub_member_directory")


def _client() -> Client:
    MembershipPlanFactory()
    user = User.objects.create_user(username="reader", password="pw")
    client = Client()
    client.force_login(user)
    return client


def _members_with_skills(numbers: range) -> None:
    # SkillFactory gets or creates by name, so every batch shares the two skills.
    approved = SkillFactory(name="Welding")
    pending = SkillFactory(name="Zorblaxing", status=Skill.Status.PENDING)
    for index in numbers:
        member = MemberFactory(full_legal_name=f"Directory Member {index:02d}")
        MemberSkillFactory(member=member, skill=approved, years_experience=3)
        MemberSkillFactory(member=member, skill=pending)


def _queries(client: Client) -> int:
    client.get(_DIRECTORY)  # warm per-session reads
    with CaptureQueriesContext(connection) as captured:
        response = client.get(_DIRECTORY)
    assert response.status_code == 200
    return len(captured.captured_queries)


def describe_member_directory_queries():
    def it_runs_the_same_number_of_queries_for_3_members_and_for_30():
        client = _client()
        _members_with_skills(range(3))
        few = _queries(client)

        _members_with_skills(range(3, 30))
        many = _queries(client)

        assert Member.objects.filter(full_legal_name__startswith="Directory").count() == 30
        assert many == few

    def it_shows_approved_skills_and_never_pending_ones():
        client = _client()
        _members_with_skills(range(3))

        html = client.get(_DIRECTORY).content.decode()

        assert html.count('<span class="pl-skill-chip">Welding<span class="pl-skill-chip__years">3y</span></span>') == 3
        assert '<span class="pl-skill-chip">Zorblaxing' not in html
