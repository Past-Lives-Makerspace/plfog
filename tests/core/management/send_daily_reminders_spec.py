"""send_daily_reminders sends the morning's reminders at once (#1503): here the space agreement
expiry source and the command itself; each other source has its own spec."""

from collections.abc import Iterator
from datetime import UTC, datetime, time, timedelta
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from classes.factories import UserFactory
from core.management.commands.send_daily_reminders import DAILY_SOURCES, lease_expiry_occurrences
from core.models import Notification
from tests.membership.factories import GuildFactory, LeaseFactory, MemberFactory

pytestmark = pytest.mark.django_db


def _at(hour: int, minute: int = 0) -> datetime:
    """Today at ``hour`` Portland time, as the real ``timezone.now()`` returns it (UTC)."""
    return timezone.make_aware(datetime.combine(timezone.localdate(), time(hour, minute))).astimezone(UTC)


@pytest.fixture(autouse=True)
def _morning_run() -> Iterator[None]:
    """Every case runs as the morning run does, at 6 AM Portland time, unless it says otherwise."""
    with patch("django.utils.timezone.now", return_value=_at(6)):
        yield


def _lease_ending_in(days: int, tenant=None):
    tenant = tenant if tenant is not None else UserFactory().member  # type: ignore[attr-defined]
    return LeaseFactory(tenant_obj=tenant, end_date=timezone.localdate() + timedelta(days=days))


def describe_space_agreement_expiry():
    def it_tells_the_tenant_on_the_morning_30_days_out():
        _lease_ending_in(30)
        call_command("send_daily_reminders", stdout=StringIO())
        assert Notification.objects.filter(trigger="lease_expiring").count() == 1

    def it_waits_for_an_agreement_ending_later():
        _lease_ending_in(31)
        call_command("send_daily_reminders", stdout=StringIO())
        assert not Notification.objects.filter(trigger="lease_expiring").exists()

    def it_tells_the_tenant_of_an_agreement_saved_inside_the_30_days():
        _lease_ending_in(12)
        call_command("send_daily_reminders", stdout=StringIO())
        assert Notification.objects.filter(trigger="lease_expiring").count() == 1

    def it_tells_nobody_about_an_agreement_that_has_ended():
        _lease_ending_in(-1)
        call_command("send_daily_reminders", stdout=StringIO())
        assert not Notification.objects.filter(trigger="lease_expiring").exists()

    def it_tells_them_once_however_many_runs_that_day():
        _lease_ending_in(30)
        call_command("send_daily_reminders", stdout=StringIO())
        with patch("django.utils.timezone.now", return_value=_at(15)):
            call_command("send_daily_reminders", stdout=StringIO())
        assert Notification.objects.filter(trigger="lease_expiring").count() == 1

    def it_skips_a_member_with_no_account():
        _lease_ending_in(30, tenant=MemberFactory())
        assert list(lease_expiry_occurrences(_at(6), _at(6) + timedelta(days=1))) == []

    def it_skips_a_guild_tenant():
        _lease_ending_in(30, tenant=GuildFactory())
        assert list(lease_expiry_occurrences(_at(6), _at(6) + timedelta(days=1))) == []


def describe_the_command():
    def it_says_how_many_it_sent():
        out = StringIO()
        with patch("core.management.commands.send_daily_reminders.run_daily", return_value=2) as run:
            call_command("send_daily_reminders", stdout=out)
        run.assert_called_once_with(DAILY_SOURCES)
        assert "Sent 2 reminder(s)." in out.getvalue()
