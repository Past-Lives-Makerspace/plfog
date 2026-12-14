"""backfill_tour_credits (#1311): credits for members who joined since tours began, told like new ones."""

from __future__ import annotations

from datetime import datetime, time, timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.management import call_command
from django.utils import timezone

from billing.models import TourCredit
from billing.tour_credits import TOURS_BEGAN
from core.models import EventDelivery
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

pytestmark = pytest.mark.django_db

SINCE = timezone.make_aware(datetime.combine(TOURS_BEGAN, time.min))


def _joined(at: datetime, *, toured: datetime | None = None, **member_kwargs: Any) -> Member:
    """A member stamped as 0323 stamps a Join Date of ``at``, toured under their email (a day before ``at``
    unless ``toured`` says when); the live path never ran."""
    member_kwargs.setdefault("join_date", timezone.localdate(at))
    member = MemberFactory(_pre_signup_email=f"joined{Member.objects.count()}@example.com", **member_kwargs)
    Member.objects.filter(pk=member.pk).update(became_member_at=at)
    started = toured or at - timedelta(days=1)
    TourBookingFactory(
        status=TourBooking.Status.ATTENDED,
        visitor_email=member._pre_signup_email,
        starts_at=started,
        ends_at=started + timedelta(hours=1),
    )
    return member


def _run(*flags: str) -> str:
    out = StringIO()
    call_command("backfill_tour_credits", *flags, stdout=out)
    return out.getvalue()


def describe_backfill_tour_credits():
    def it_records_credits_for_members_who_joined_since_tours_began():
        joined = _joined(SINCE)
        _joined(SINCE - timedelta(seconds=1))

        output = _run()

        credit = TourCredit.objects.get()
        assert (credit.new_member, credit.origin) == (joined, TourCredit.Origin.BACKFILL)
        assert "Recorded 1 credit(s)." in output
        assert f"for member {joined.pk}" in output

    def it_counts_a_member_who_has_since_left():
        _joined(SINCE, status=Member.Status.FORMER)

        _run()

        assert TourCredit.objects.count() == 1

    def it_creates_nothing_the_second_time():
        _joined(SINCE)
        _run()

        output = _run()

        assert TourCredit.objects.count() == 1
        assert "Recorded 0 credit(s)." in output

    def it_writes_nothing_on_a_dry_run():
        joined = _joined(SINCE)

        output = _run("--dry-run")

        assert not TourCredit.objects.exists()
        assert not EventDelivery.objects.exists()
        assert "Would record 1 credit(s)." in output
        assert f"for member {joined.pk}" in output

    def it_counts_a_tour_later_on_the_day_they_joined():
        _joined(SINCE + timedelta(days=14), toured=SINCE + timedelta(days=14, hours=20))

        _run()

        assert TourCredit.objects.count() == 1

    def it_never_counts_a_tour_after_they_joined():
        _joined(SINCE + timedelta(days=14), toured=SINCE + timedelta(days=18))

        output = _run()

        assert not TourCredit.objects.exists()
        assert "Recorded 0 credit(s)." in output

    def describe_a_member_with_no_join_date():
        def _no_join_date(made: datetime) -> Member:
            """A row with no Join Date made at ``made``, stamped from it as 0323 does, toured two days before."""
            member = _joined(made, toured=made - timedelta(days=2), join_date=None)
            Member.objects.filter(pk=member.pk).update(created_at=made)
            return member

        def it_counts_a_row_made_since_tours_began():
            member = _no_join_date(SINCE + timedelta(days=10))

            output = _run()

            assert TourCredit.objects.get().new_member == member
            assert f"no Join Date: member {member.pk}" in output

        @pytest.mark.parametrize("flags", [(), ("--dry-run",)])
        def it_skips_and_names_a_row_on_file_before_tours_began(flags):
            member = _no_join_date(SINCE - timedelta(days=600))

            output = _run(*flags)

            assert not TourCredit.objects.exists()
            assert f"no Join Date, on file before tours began: skipped member {member.pk}" in output

        def it_skips_the_line_when_they_earn_nobody_anything():
            member = MemberFactory(join_date=None, _pre_signup_email="untoured@example.com")

            assert f"no Join Date: member {member.pk}" not in _run()

        def it_still_credits_nobody_for_a_former_member():
            member = _no_join_date(SINCE + timedelta(days=10))
            MemberFactory(status=Member.Status.FORMER, _pre_signup_email=member._pre_signup_email.upper())

            _run()

            assert not TourCredit.objects.exists()

    def it_leaves_recorded_credits_out_of_a_dry_run():
        _joined(SINCE)
        _run()

        assert "Would record 0 credit(s)." in _run("--dry-run")
