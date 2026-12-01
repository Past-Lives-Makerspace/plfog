"""BDD specs for the one time Mailchimp exclusion tags backfill (#1396 part 2).

Mailchimp HTTP is patched (``requests.post`` and ``requests.put``); nothing reaches the real API.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from allauth.account.models import EmailAddress
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory, RegistrationFactory
from classes.models import Registration
from core.mailchimp_tags import ContactHistory, exclusion_backfill
from core.models import MailchimpSeriesEntry, SiteConfiguration
from membership.models import Member
from tests.membership.factories import MemberEmailFactory, MemberFactory
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

pytestmark = pytest.mark.django_db

TODAY = date(2027, 3, 10)
POST = "core.integrations.mailchimp.requests.post"
PUT = "core.integrations.mailchimp.requests.put"


def _local(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(16)))


@pytest.fixture(autouse=True)
def frozen_today() -> Iterator[None]:
    with patch("django.utils.timezone.now", return_value=_local(TODAY)):
        yield


@pytest.fixture
def mailchimp_on() -> None:
    site = SiteConfiguration.load()
    site.mailchimp_api_key = "abc-us17"
    site.mailchimp_list_id = "LISTID"
    site.save()


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.ok = 200 <= status < 300
    response.status_code = status
    response.text = ""
    return response


def _class(email: str, day: date = TODAY - timedelta(days=1)) -> Registration:
    offering = ClassOfferingFactory()
    ClassSessionFactory(class_offering=offering, starts_at=_local(day))
    return cast(
        "Registration",
        RegistrationFactory(email=email, class_offering=offering, status=Registration.Status.CONFIRMED),
    )


def _tour(email: str, status: str = TourBooking.Status.BOOKED) -> TourBooking:
    return cast("TourBooking", TourBookingFactory(guide=None, visitor_email=email, status=status))


def _sent(post: MagicMock) -> dict[str, dict[str, str]]:
    """Each POSTed contact hash's tags, as name to status."""
    return {
        call.args[0].split("/members/")[1].split("/")[0]: {
            row["name"]: row["status"] for row in call.kwargs["json"]["tags"]
        }
        for call in post.call_args_list
    }


def describe_exclusion_backfill():
    def it_lists_each_contact_with_only_the_exclusion_tags_it_should_carry(django_user_model):
        _class("Twice@example.com")
        _class("twice@example.com")
        _tour("toured@example.com")
        _tour("cancelled@example.com", status=TourBooking.Status.CANCELLED)
        _class("once@example.com")
        MemberFactory(_pre_signup_email="active@example.com", status=Member.Status.ACTIVE)
        MemberFactory(_pre_signup_email="former@example.com", status=Member.Status.FORMER)
        MemberFactory(_pre_signup_email="guest@example.com", status=Member.Status.GUEST)
        MemberEmailFactory(email="alias@example.com", member=MemberFactory(status=Member.Status.ACTIVE))
        user = django_user_model.objects.create_user(username="sam", email="sam@example.com", password="x")
        member = Member.objects.get(user=user)
        member._pre_signup_email = ""
        member.status = Member.Status.FORMER
        member.save()
        EmailAddress.objects.filter(user=user).update(verified=True)
        backfill = exclusion_backfill()
        assert backfill["twice@example.com"] == ["second-time-student"]
        assert backfill["toured@example.com"] == ["has-booked-tour"]
        assert backfill["active@example.com"] == ["member"]
        assert backfill["alias@example.com"] == ["member"]
        assert backfill["former@example.com"] == ["former-member"]
        assert backfill["sam@example.com"] == ["former-member"]
        assert not {"once@example.com", "cancelled@example.com", "guest@example.com"} & backfill.keys()

    def it_loads_the_same_history_as_reading_one_contact():
        _class("Ana@example.com")
        _tour("ana@example.com")
        MemberFactory(_pre_signup_email="ANA@example.com", status=Member.Status.FORMER)
        MailchimpSeriesEntry.objects.create(email="ana@example.com", series=MailchimpSeriesEntry.Series.TOUR_TAKERS)
        loaded = {history.email: history for history in ContactHistory.load_all()}
        assert loaded["ana@example.com"] == ContactHistory.load("ana@example.com")

    def it_reads_the_same_number_of_queries_for_two_contacts_or_twenty():
        def queries_for(contacts: int) -> int:
            for n in range(contacts):
                _class(f"c{contacts}-{n}@example.com")
                _tour(f"c{contacts}-{n}@example.com")
                MemberEmailFactory(email=f"m{contacts}-{n}@example.com")
            with CaptureQueriesContext(connection) as queries:
                exclusion_backfill()
            return len(queries)

        assert queries_for(2) == queries_for(20)


def describe_backfill_mailchimp_tags_command():
    def it_sends_nothing_on_a_dry_run_and_prints_the_counts(mailchimp_on, capsys):
        _class("twice@example.com")
        _class("twice@example.com")
        _tour("twice@example.com")
        with patch(POST) as post, patch(PUT) as put:
            call_command("backfill_mailchimp_tags", "--dry-run")
        post.assert_not_called()
        put.assert_not_called()
        out = capsys.readouterr().out
        # The class factory's instructors are active members, so they count too.
        members = sum("member" in tags for tags in exclusion_backfill().values())
        assert f"{len(exclusion_backfill())} contact(s)" in out
        assert "second-time-student: 1" in out
        assert "has-booked-tour: 1" in out
        assert f"\n  member: {members}\n" in out
        assert "former-member: 0" in out
        assert "Dry run" in out

    def it_adds_only_the_exclusion_tags_never_a_start_tag_or_a_subscribe(mailchimp_on, capsys):
        _tour("toured@example.com", status=TourBooking.Status.ATTENDED)
        TourBooking.objects.filter(visitor_email="toured@example.com").update(
            starts_at=_local(TODAY - timedelta(days=1))
        )
        with patch(POST, return_value=_response(204)) as post, patch(PUT) as put:
            call_command("backfill_mailchimp_tags")
        put.assert_not_called()
        assert list(_sent(post).values()) == [{"has-booked-tour": "active"}]
        assert not MailchimpSeriesEntry.objects.exists()
        assert "Tagged 1, not on the list 0, failed 0." in capsys.readouterr().out

    def it_skips_a_contact_not_on_the_list(mailchimp_on, capsys):
        _tour("stranger@example.com")
        with patch(POST, return_value=_response(404)):
            call_command("backfill_mailchimp_tags")
        assert "Tagged 0, not on the list 1, failed 0." in capsys.readouterr().out

    def it_writes_every_contact_then_fails_when_any_write_failed(mailchimp_on, capsys):
        _tour("a@example.com")
        _tour("b@example.com")
        with (
            patch(POST, side_effect=[_response(500), _response(204)]) as post,
            pytest.raises(CommandError, match="Run it again"),
        ):
            call_command("backfill_mailchimp_tags")
        assert post.call_count == 2
        assert "Tagged 1, not on the list 0, failed 1." in capsys.readouterr().out

    def it_refuses_to_run_without_mailchimp_set_up():
        _tour("a@example.com")
        with patch(POST) as post, pytest.raises(CommandError, match="not set up"):
            call_command("backfill_mailchimp_tags")
        post.assert_not_called()
