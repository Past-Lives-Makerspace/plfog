"""Home's Needs Attention asks a Tour Guide with no tour hours to set them (#1392)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from hub import home as hub_home
from membership.models import AdminCapability, DiscordReconnectNudge, Member
from tests.membership.factories import MembershipPlanFactory
from tests.tours.factories import TourHoursFactory
from tours import setup as tour_setup

pytestmark = pytest.mark.django_db

HOME = reverse("hub_home")
TOUR_GUIDE = AdminCapability.Capability.TOUR_GUIDE
FULL_TOUR_GUIDE = AdminCapability.Capability.FULL_TOUR_GUIDE


def _signed_in(client: Client, *, guide: bool = True, full: bool = True, role: str = Member.FogRole.MEMBER) -> Member:
    MembershipPlanFactory()
    user = User.objects.create_user(username="ada", password="pass", email="ada@example.com")
    member = user.member
    member.fog_role = role
    member.save(update_fields=["fog_role"])
    if guide:
        member.admin_capabilities.create(capability=TOUR_GUIDE)
    if guide and full:
        member.admin_capabilities.create(capability=FULL_TOUR_GUIDE)
    client.force_login(user)
    return member


def _group(html: str) -> str:
    block = html.split('data-block="needs-attention"')[1].split("</section>")[0]
    return block.split("data-needs-attention-tour-hours")[1].split("</ul>")[0]


def describe_the_set_your_tour_hours_row():
    def it_asks_a_guide_with_no_hours_and_opens_my_hours_at_every_week(client: Client):
        _signed_in(client)
        response = client.get(HOME)
        assert response.context["needs_tour_hours"] is True
        group = _group(response.content.decode())
        assert 'data-guidance-target="home.tour-hours"' in group
        assert "Post your tour hours so visitors can book you" in group
        assert f'href="{reverse("hours:my_hours")}#every-week"' in group
        assert "data-tour-hours-home>Set Your Hours</a>" in group

    def it_renders_needs_attention_for_this_row_alone(client: Client):
        _signed_in(client)
        content = client.get(HOME).content.decode()
        assert content.count('data-block="needs-attention"') == 1
        assert "data-needs-attention-discord" not in content

    def it_is_gone_once_the_guide_has_weekly_hours(client: Client):
        member = _signed_in(client)
        TourHoursFactory(guide=member)
        response = client.get(HOME)
        assert response.context["needs_tour_hours"] is False
        assert b"data-needs-attention-tour-hours" not in response.content

    def it_is_gone_once_the_guide_has_only_dated_hours(client: Client):
        member = _signed_in(client)
        day = timezone.localdate() + timedelta(days=10)
        TourHoursFactory(guide=member, date=day, weekday=day.weekday())
        assert client.get(HOME).context["needs_tour_hours"] is False

    def it_never_asks_a_member_without_tour_guide(client: Client):
        _signed_in(client, guide=False)
        response = client.get(HOME)
        assert response.context["needs_tour_hours"] is False
        assert b"data-needs-attention-tour-hours" not in response.content

    def it_never_asks_a_limited_tour_guide(client: Client):
        # #1451: only Full Tour Guides have tour hours to set.
        _signed_in(client, full=False)
        response = client.get(HOME)
        assert response.context["needs_tour_hours"] is False
        assert b"data-needs-attention-tour-hours" not in response.content

    def it_never_asks_an_admin_without_the_grant(client: Client):
        member = _signed_in(client, guide=False, role=Member.FogRole.ADMIN)
        assert b"data-needs-attention-tour-hours" not in client.get(HOME).content
        assert hub_home._needs_tour_hours(member) is False

    def it_leaves_reconnect_discords_dismiss_on_its_own_group(client: Client):
        member = _signed_in(client)
        member.discord_user_id = "10"
        member.save(update_fields=["discord_user_id"])
        DiscordReconnectNudge.objects.create(member=member)
        content = client.get(HOME).content.decode()
        discord = content.split("data-needs-attention-discord")[1].split("</ul>")[0]
        assert 'hx-target="closest .pl-home-group"' in discord


def describe_has_tour_hours():
    def it_matches_the_get_set_up_cards_hours_step(client: Client):
        member = _signed_in(client)
        assert tour_setup.has_tour_hours(member) is False
        assert tour_setup.HOURS not in tour_setup.tour_guide_facts(member).done
        TourHoursFactory(guide=member)
        assert tour_setup.has_tour_hours(member) is True
        assert tour_setup.HOURS in tour_setup.tour_guide_facts(member).done
