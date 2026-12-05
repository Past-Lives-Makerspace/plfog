"""The Social Media Settings tab: the monthly boost budget and the rules (#1457; Morlock, 2026-12-04).

Every kind of boost counts against one monthly budget, $400 to start. Settings is all about boosting,
so it is the Social Media Managers' and admins' alone, as is the calendar's spend line.
"""

from __future__ import annotations

import datetime

import pytest
from django.urls import reverse
from django.utils import timezone

from membership.models import AdminCapability, Member
from social.models import SocialSettings, Submission
from tests.membership.factories import MemberFactory
from tests.social.conftest import signed_in
from tests.social.factories import make_post

pytestmark = pytest.mark.django_db

SETTINGS, CALENDAR = reverse("social:settings"), reverse("social:calendar")
D = datetime.date


def _manager() -> Member:
    member: Member = MemberFactory(full_legal_name="Ottoline Brackwater")
    member.admin_capabilities.create(capability=AdminCapability.Capability.SOCIAL_MEDIA_MANAGER)
    return member


def _boosted(cents: int, starts: datetime.date, ends: datetime.date, **fields: object) -> Submission:
    return make_post(
        status=fields.pop("status", Submission.Status.SCHEDULED),
        scheduled_for=starts,
        boost_budget_cents=cents,
        boost_starts_on=starts,
        boost_ends_on=ends,
        **fields,
    )


def describe_social_settings():
    def it_starts_at_four_hundred_dollars_a_month():
        assert SocialSettings.current().monthly_boost_budget_cents == 40000

    def it_is_one_row():
        SocialSettings.current()
        SocialSettings.current()
        assert SocialSettings.objects.count() == 1

    def it_records_who_changed_the_budget():
        who = _manager()
        SocialSettings.current().set_monthly_boost_budget(50000, by=who)
        current = SocialSettings.current()
        assert (current.monthly_boost_budget_cents, current.updated_by) == (50000, who)
        assert str(current) == "Social Media settings ($500.00/month)"


def describe_boost_spend_in_month():
    def it_counts_scheduled_and_posted_boosts_by_the_days_they_run(r2):
        _boosted(1500, D(2030, 1, 3), D(2030, 1, 12))
        _boosted(6200, D(2029, 12, 25), D(2030, 1, 24), status=Submission.Status.POSTED, posted_at=timezone.now())
        assert Submission.objects.boost_spend_in_month(2030, 1) == 1500 + 4800

    def it_leaves_out_declined_and_inbox_posts(r2):
        _boosted(1500, D(2030, 1, 3), D(2030, 1, 12), status=Submission.Status.DECLINED)
        _boosted(1500, D(2030, 1, 3), D(2030, 1, 12), status=Submission.Status.INBOX)
        assert Submission.objects.boost_spend_in_month(2030, 1) == 0


def describe_the_settings_tab():
    def it_is_the_managers_alone(r2):
        assert signed_in(MemberFactory()).get(SETTINGS).status_code == 403

    def it_shows_the_budget_and_every_rule(r2):
        content = signed_in(_manager()).get(SETTINGS).content.decode()
        assert 'name="monthly_budget" step="1" min="0" inputmode="decimal" required value="400"' in content
        assert content.count("data-social-rule>") == 7
        assert "Wednesday" in content and "12:00 PM" in content
        assert 'aria-current="page" data-social-tab="settings"' in content

    def it_keeps_cents_on_a_budget_that_has_them(r2):
        SocialSettings.current().set_monthly_boost_budget(40050, by=_manager())
        assert 'value="400.5"' in signed_in(_manager()).get(SETTINGS).content.decode()

    def it_saves_a_new_budget(r2):
        who = _manager()
        response = signed_in(who).post(SETTINGS, {"monthly_budget": "450"})
        assert response.status_code == 302 and response["Location"] == SETTINGS
        assert SocialSettings.current().monthly_boost_budget_cents == 45000
        assert "Last changed by" in signed_in(who).get(SETTINGS).content.decode()

    def it_refuses_a_negative_budget(r2):
        response = signed_in(_manager()).post(SETTINGS, {"monthly_budget": "-5"})
        assert response.status_code == 200
        assert SocialSettings.current().monthly_boost_budget_cents == 40000

    def it_says_when_this_month_is_over_budget(r2):
        SocialSettings.current().set_monthly_boost_budget(1000, by=_manager())
        today = timezone.localdate()
        _boosted(5000, today.replace(day=1), today.replace(day=1))
        content = signed_in(_manager()).get(SETTINGS).content.decode()
        assert "pl-social-budget--over" in content and "$40.00 over" in content


def describe_the_calendar_budget_line():
    def it_shows_the_team_the_months_spend_against_the_budget(r2):
        _boosted(1500, D(2030, 1, 3), D(2030, 1, 12))
        content = signed_in(_manager()).get(f"{CALENDAR}?month=2030-01").content.decode()
        assert "Boosts this month: $15.00 of $400.00." in content

    def it_never_shows_a_member_a_word_about_boosting(r2):
        _boosted(1500, D(2030, 1, 3), D(2030, 1, 12))
        content = signed_in(MemberFactory()).get(f"{CALENDAR}?month=2030-01").content.decode()
        assert "data-social-month-budget" not in content
