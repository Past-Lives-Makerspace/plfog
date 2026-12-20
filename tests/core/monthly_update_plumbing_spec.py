"""BDD specs for the pieces the Monthly Update (#1778) adds to shared modules: the role lookup for many
members (core/whats_new.py), the event stop link (core/email_prefs.py) and one row's switch-off
(core/events/preferences.py)."""

from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.core import signing
from django.utils import timezone

from core.email_prefs import (
    StopLink,
    event_stop_url,
    finalize_stop_link,
    make_event_stop_token,
    read_event_stop_token,
)
from core.events.channels import Channel
from core.events.preferences import turn_off_email, wants
from core.events.registry import MONTHLY_UPDATE
from core.models import NotificationPreference
from core.whats_new import EMAIL_TABS, email_tabs
from membership.models import AdminCapability, GuildStaffMembership, Member
from tests.membership.factories import GuildFactory, MembershipPlanFactory

pytestmark = pytest.mark.django_db


def _user(username: str) -> User:
    return User.objects.create_user(
        username=username, email=f"{username}@example.com", password="p", last_login=timezone.now()
    )


def describe_email_tabs():
    @pytest.fixture(autouse=True)
    def plan() -> None:
        MembershipPlanFactory()

    def it_is_the_three_tabs_below_for_admins():
        assert EMAIL_TABS == ("members", "instructors", "guild-staff")

    def it_reads_every_members_roles_in_one_query(django_assert_num_queries):
        plain, teacher, lead, staffer, admin = (
            _user(name) for name in ("plain", "teacher", "lead", "staffer", "admin")
        )
        Member.objects.filter(user=teacher).update(instructor_slug="teacher")
        guild = GuildFactory(guild_lead=lead.member)
        GuildStaffMembership.objects.create(
            guild=guild, member=staffer.member, role=GuildStaffMembership.Role.TREASURER
        )
        Member.objects.filter(user=admin).update(fog_role=Member.FogRole.ADMIN)
        AdminCapability.objects.create(member=admin.member, capability=AdminCapability.Capability.REFUNDS)
        ids = [user.pk for user in (plain, teacher, lead, staffer, admin)]
        with django_assert_num_queries(1):
            tabs = email_tabs(ids)
        assert tabs == {
            plain.pk: frozenset({"members"}),
            teacher.pk: frozenset({"members", "instructors"}),
            lead.pk: frozenset({"members", "guild-staff"}),
            staffer.pk: frozenset({"members", "guild-staff"}),
            admin.pk: frozenset({"members"}),
        }


def describe_event_stop_link():
    def it_signs_and_reads_an_event_key_and_a_lowercased_address():
        assert read_event_stop_token(make_event_stop_token(MONTHLY_UPDATE, " Me@Example.com ")) == (
            MONTHLY_UPDATE,
            "me@example.com",
        )

    def it_refuses_a_token_this_site_did_not_sign():
        assert read_event_stop_token("not-a-token") is None

    @pytest.mark.parametrize("payload", [5, ["k"], [5, "a@b.co"], ["", "a@b.co"], ["k", ""], ["k", 6]])
    def it_refuses_a_signed_payload_of_the_wrong_shape(payload: object):
        assert read_event_stop_token(signing.dumps(payload, salt="event-email-stop")) is None

    def it_refuses_a_past_students_token():
        from core.email_prefs import make_stop_token

        assert read_event_stop_token(make_stop_token(7, "a@b.co")) is None

    def describe_StopLink_for_event():
        def it_names_the_event_and_a_fresh_placeholder():
            first, second = StopLink.for_event(MONTHLY_UPDATE), StopLink.for_event(MONTHLY_UPDATE)
            assert (first.event_key, first.instructor_pk) == (MONTHLY_UPDATE, None)
            assert first.placeholder != second.placeholder
            assert re.fullmatch(r"__PL_STOP_[0-9a-f]{32}__", first.placeholder)
            assert first.url == event_stop_url(first.placeholder)

        def it_fails_loudly_on_an_unregistered_event():
            with pytest.raises(KeyError):
                StopLink.for_event("no.such.event")

        def it_fills_the_one_recipients_token_and_returns_the_event_stop_page():
            link = StopLink.for_event(MONTHLY_UPDATE)
            text, html, url = finalize_stop_link(f"stop {link.placeholder}", None, ["me@example.com"], link)
            token = text.removeprefix("stop ")
            assert read_event_stop_token(token) == (MONTHLY_UPDATE, "me@example.com")
            assert url == event_stop_url(token)


def describe_turn_off_email():
    @pytest.fixture
    def member() -> User:
        MembershipPlanFactory()
        return _user("quiet")

    def it_saves_the_row_off_as_the_members_own_choice(member):
        assert wants(member, MONTHLY_UPDATE, Channel.EMAIL) is True
        turn_off_email(member, MONTHLY_UPDATE)
        turn_off_email(member, MONTHLY_UPDATE)
        row = NotificationPreference.objects.get(user=member, event_key=MONTHLY_UPDATE, channel=Channel.EMAIL.value)
        assert (row.enabled, row.changed_by) == (False, member)
        assert row.changed_at is not None
        assert wants(member, MONTHLY_UPDATE, Channel.EMAIL) is False

    def it_refuses_an_event_whose_email_cannot_be_turned_off(member):
        with pytest.raises(ValueError):
            turn_off_email(member, "refund_issued")

    def it_refuses_an_event_with_no_email(member):
        from core.events.registry import all_events

        no_email = next(event for event in all_events() if not event.has_channel(Channel.EMAIL))
        with pytest.raises(ValueError):
            turn_off_email(member, no_email.key)
