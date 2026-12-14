"""Tour and referral credits (#1311): $50 to a new member's tour guide and to whoever referred them."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.utils import timezone
from factory.django import mute_signals

from billing.models import TourCredit
from billing.tour_credits import (
    TOURS_BEGAN,
    due_credits,
    find_referrer,
    phone_digits,
    record_tour_credits,
    tours_count_until,
)
from core.models import EventDelivery, Notification
from membership.models import Member
from tests.membership.factories import MemberEmailFactory, MemberFactory
from tests.tours.factories import TourBookingFactory
from tours.kiosk import full_name_matches
from tours.models import TourBooking

pytestmark = pytest.mark.django_db


def _linked(email: str, **member_kwargs: Any) -> Member:
    """A member with a login account, so a notice can reach them."""
    member = MemberFactory(_pre_signup_email=email, **member_kwargs)
    with mute_signals(post_save):
        user = User.objects.create_user(username=f"member_{member.pk}", email=email)
    member.user = user
    member.save(update_fields=["user"])
    return member


def _invited(**member_kwargs: Any) -> Member:
    """Someone signed up but not yet Active: never a member."""
    defaults: dict[str, Any] = {
        "status": Member.Status.INVITED,
        "full_legal_name": "Olivia Vantongeren",
        "_pre_signup_email": "olivia.v@example.com",
        "join_date": None,
    }
    return MemberFactory(**{**defaults, **member_kwargs})


def _tour(**booking_kwargs: Any) -> TourBooking:
    """An attended tour two days ago, given by a guide with a login account."""
    started = timezone.now() - timedelta(days=2)
    defaults: dict[str, Any] = {
        "starts_at": started,
        "ends_at": started + timedelta(hours=1),
        "status": TourBooking.Status.ATTENDED,
        "guide": booking_kwargs.pop("guide", None) or _linked(f"guide{TourBooking.objects.count()}@example.com"),
        "visitor_name": "Somebody Else",
        "visitor_email": "olivia.v@example.com",
    }
    return TourBookingFactory(**{**defaults, **booking_kwargs})


def _join(member: Member, captured: Any, status: str = Member.Status.ACTIVE) -> Member:
    """Save ``member`` Active and run what the save queued, as the worker would."""
    with captured(execute=True):
        member.status = status
        member.save()
    return member


def _credits(**filters: Any) -> list[tuple[str, int, int]]:
    return sorted(TourCredit.objects.filter(**filters).values_list("kind", "earner_id", "new_member_id"))


def describe_joining():
    def it_credits_the_guide_of_the_attended_tour_matched_by_email(django_capture_on_commit_callbacks):
        tour = _tour(visitor_email="Olivia.V@Example.com")
        member = _join(_invited(), django_capture_on_commit_callbacks)

        credit = TourCredit.objects.get()
        assert (credit.kind, credit.earner, credit.new_member, credit.tour) == (
            TourCredit.Kind.TOUR,
            tour.guide,
            member,
            tour,
        )
        assert (credit.amount_cents, credit.matched_by, credit.origin) == (
            5000,
            TourCredit.MatchedBy.EMAIL,
            TourCredit.Origin.JOINED,
        )

    def it_credits_the_one_active_member_the_referral_names(django_capture_on_commit_callbacks):
        referrer = MemberFactory(full_legal_name="Zephyrine Quillfeather")
        tour = _tour(referred_by="zephyrine")
        member = _join(_invited(), django_capture_on_commit_callbacks)

        assert _credits() == sorted(
            [(TourCredit.Kind.TOUR, tour.guide_id, member.pk), (TourCredit.Kind.REFERRAL, referrer.pk, member.pk)]
        )

    def it_gives_two_credits_when_the_guide_is_also_the_referrer(django_capture_on_commit_callbacks):
        guide = _linked("guide@example.com", full_legal_name="Zephyrine Quillfeather")
        _tour(guide=guide, referred_by="Zephyrine Quillfeather")
        member = _join(_invited(), django_capture_on_commit_callbacks)

        assert _credits(earner=guide) == [
            (TourCredit.Kind.REFERRAL, guide.pk, member.pk),
            (TourCredit.Kind.TOUR, guide.pk, member.pk),
        ]

    def it_never_credits_the_new_member_for_themself(django_capture_on_commit_callbacks):
        member = _invited()
        _tour(guide=member, referred_by="Olivia Vantongeren")
        _join(member, django_capture_on_commit_callbacks)

        assert not TourCredit.objects.exists()

    def it_counts_a_member_who_joins_as_a_new_active_row(django_capture_on_commit_callbacks):
        tour = _tour()
        with django_capture_on_commit_callbacks(execute=True):
            member = _invited(status=Member.Status.ACTIVE)

        assert _credits() == [(TourCredit.Kind.TOUR, tour.guide_id, member.pk)]

    def it_counts_a_guest_turning_active(django_capture_on_commit_callbacks):
        _tour()
        _join(_invited(status=Member.Status.GUEST), django_capture_on_commit_callbacks)

        assert TourCredit.objects.count() == 1

    def it_credits_nothing_but_the_referral_for_a_tour_with_no_guide(django_capture_on_commit_callbacks):
        referrer = MemberFactory(full_legal_name="Zephyrine Quillfeather")
        tour = _tour()
        TourBooking.objects.filter(pk=tour.pk).update(guide=None, referred_by="Zephyrine Q")
        member = _join(_invited(), django_capture_on_commit_callbacks)

        assert _credits() == [(TourCredit.Kind.REFERRAL, referrer.pk, member.pk)]

    def describe_referrals_that_earn_nothing():
        def it_skips_a_name_no_active_member_has(django_capture_on_commit_callbacks):
            MemberFactory(full_legal_name="Zephyrine Quillfeather", status=Member.Status.FORMER)
            _tour(referred_by="Zephyrine")
            _join(_invited(), django_capture_on_commit_callbacks)

            assert _credits(kind=TourCredit.Kind.REFERRAL) == []

        def it_skips_a_name_two_active_members_share(django_capture_on_commit_callbacks):
            MemberFactory(full_legal_name="Zephyrine Quillfeather")
            MemberFactory(full_legal_name="Zephyrine Okonkwo-Bramble")
            _tour(referred_by="Zephyrine")
            _join(_invited(), django_capture_on_commit_callbacks)

            assert _credits(kind=TourCredit.Kind.REFERRAL) == []
            assert TourCredit.objects.filter(kind=TourCredit.Kind.TOUR).count() == 1

        def it_matches_a_preferred_name():
            joining = _invited()
            named = MemberFactory(full_legal_name="Quinn Ashdown", preferred_name="Wrenna Thistlewood")

            assert find_referrer("Wrenna", joining) == named

        def it_ignores_a_blank_answer():
            assert find_referrer("  ", _invited()) is None

    def describe_someone_who_was_a_member_before():
        def it_credits_nobody_when_a_former_row_has_their_email(django_capture_on_commit_callbacks):
            MemberFactory(status=Member.Status.FORMER, _pre_signup_email="old@example.com")
            member = _invited()
            MemberEmailFactory(member=member, email="old@example.com")
            _tour()
            _join(member, django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()

        @pytest.mark.parametrize("earlier", [Member.Status.FORMER, Member.Status.SUSPENDED])
        def it_credits_nobody_when_their_own_row_was_a_member(earlier, django_capture_on_commit_callbacks):
            member = _invited(status=earlier)
            _tour()
            _join(member, django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()

        def it_gives_no_second_credit_for_active_former_active(django_capture_on_commit_callbacks):
            _tour()
            member = _join(_invited(), django_capture_on_commit_callbacks)
            _join(member, django_capture_on_commit_callbacks, status=Member.Status.FORMER)
            _join(member, django_capture_on_commit_callbacks)

            assert TourCredit.objects.count() == 1

        def it_keeps_the_credit_when_the_member_leaves(django_capture_on_commit_callbacks):
            _tour()
            member = _join(_invited(), django_capture_on_commit_callbacks)
            _join(member, django_capture_on_commit_callbacks, status=Member.Status.FORMER)

            assert TourCredit.objects.filter(new_member=member).count() == 1

    def describe_finding_the_tour():
        @pytest.mark.parametrize(
            "status", [TourBooking.Status.BOOKED, TourBooking.Status.CANCELLED, TourBooking.Status.NO_SHOW]
        )
        def it_credits_nothing_for_a_tour_not_attended(status, django_capture_on_commit_callbacks):
            _tour(status=status)
            _join(_invited(), django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()

        def it_credits_nothing_with_no_tour_at_all(django_capture_on_commit_callbacks):
            _join(_invited(_pre_signup_email=""), django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()

        def it_takes_the_newest_attended_tour(django_capture_on_commit_callbacks):
            now = timezone.now()
            _tour(starts_at=now - timedelta(days=20), ends_at=now - timedelta(days=20, hours=-1))
            newest = _tour(starts_at=now - timedelta(days=2), ends_at=now - timedelta(days=2, hours=-1))
            _join(_invited(), django_capture_on_commit_callbacks)

            assert TourCredit.objects.get().tour == newest

        def it_prefers_an_email_match_to_a_newer_name_match(django_capture_on_commit_callbacks):
            now = timezone.now()
            by_email = _tour(starts_at=now - timedelta(days=20), ends_at=now - timedelta(days=20, hours=-1))
            _tour(
                visitor_email="someone.else@example.com",
                visitor_name="Olivia Vantongeren",
                starts_at=now - timedelta(days=2),
                ends_at=now - timedelta(days=2, hours=-1),
            )
            _join(_invited(), django_capture_on_commit_callbacks)

            assert TourCredit.objects.get().tour == by_email

        def it_matches_the_tour_booked_from_their_account(django_capture_on_commit_callbacks):
            member = _linked("olivia.account@example.com", status=Member.Status.INVITED, join_date=None)
            tour = _tour(visitor_email="", user=member.user)
            _join(member, django_capture_on_commit_callbacks)

            credit = TourCredit.objects.get()
            assert (credit.tour, credit.matched_by) == (tour, TourCredit.MatchedBy.ACCOUNT)

        def it_matches_the_visitors_full_name(django_capture_on_commit_callbacks):
            tour = _tour(visitor_email="", visitor_name="olivia  VANTONGEREN")
            _join(_invited(), django_capture_on_commit_callbacks)

            credit = TourCredit.objects.get()
            assert (credit.tour, credit.matched_by) == (tour, TourCredit.MatchedBy.NAME)

        def it_matches_the_preferred_full_name(django_capture_on_commit_callbacks):
            _tour(visitor_email="", visitor_name="Livvy Vantongeren")
            _join(_invited(preferred_name="Livvy Vantongeren"), django_capture_on_commit_callbacks)

            assert TourCredit.objects.get().matched_by == TourCredit.MatchedBy.NAME

        def it_never_matches_a_first_name_alone(django_capture_on_commit_callbacks):
            _tour(visitor_email="", visitor_name="Olivia")
            _join(_invited(), django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()

        def it_matches_the_phone_number(django_capture_on_commit_callbacks):
            tour = _tour(visitor_email="", visitor_phone="503.555.0142")
            _join(_invited(phone="+1 (503) 555-0142"), django_capture_on_commit_callbacks)

            credit = TourCredit.objects.get()
            assert (credit.tour, credit.matched_by) == (tour, TourCredit.MatchedBy.PHONE)

        def it_never_matches_a_short_phone(django_capture_on_commit_callbacks):
            _tour(visitor_email="", visitor_phone="0142")
            _join(_invited(phone="0142"), django_capture_on_commit_callbacks)

            assert not TourCredit.objects.exists()


def describe_the_task():
    def it_runs_after_commit_never_inside_the_save(django_capture_on_commit_callbacks):
        _tour()
        member = _invited()
        with django_capture_on_commit_callbacks(execute=False) as callbacks:
            member.status = Member.Status.ACTIVE
            member.save()

        assert callbacks
        assert not TourCredit.objects.exists()

    def it_is_safe_to_run_twice(django_capture_on_commit_callbacks):
        _tour(referred_by="Zephyrine")
        MemberFactory(full_legal_name="Zephyrine Quillfeather")
        member = _join(_invited(), django_capture_on_commit_callbacks)

        record_tour_credits.call(member.pk)

        assert TourCredit.objects.count() == 2

    def it_does_nothing_for_a_member_that_is_gone():
        record_tour_credits.call(999_999)

        assert not TourCredit.objects.exists()


def describe_became_member_at():
    def it_stamps_a_row_the_first_time_it_is_a_member():
        member = _invited()
        assert member.became_member_at is None

        member.status = Member.Status.ACTIVE
        member.save(update_fields=["status"])

        member.refresh_from_db()
        assert member.became_member_at is not None

    def it_never_moves_the_stamp(django_capture_on_commit_callbacks):
        member = _join(_invited(), django_capture_on_commit_callbacks)
        first = member.became_member_at
        _join(member, django_capture_on_commit_callbacks, status=Member.Status.FORMER)
        _join(member, django_capture_on_commit_callbacks)

        member.refresh_from_db()
        assert member.became_member_at == first

    def it_ignores_a_save_that_leaves_status_out():
        member = _invited()
        Member.objects.filter(pk=member.pk).update(status=Member.Status.ACTIVE)
        member.refresh_from_db()

        member.save(update_fields=["phone"])

        member.refresh_from_db()
        assert member.became_member_at is None


def describe_the_notice():
    def it_tells_the_earner_once_by_bell_and_email(django_capture_on_commit_callbacks):
        tour = _tour()
        member = _join(_invited(), django_capture_on_commit_callbacks)
        credit = TourCredit.objects.get()

        record_tour_credits.call(member.pk)

        deliveries = EventDelivery.objects.filter(event_key="billing.tour_credit_earned")
        assert set(deliveries.values_list("period", flat=True)) == {f"tour_credit:{credit.pk}"}
        assert {"in_app", "email"} <= set(deliveries.values_list("channel", flat=True))
        assert deliveries.count() == len(set(deliveries.values_list("channel", flat=True)))
        bell = Notification.objects.get(user=tour.guide.user)
        assert bell.title == "You earned a $50 tour credit"
        assert bell.body == "You earned a $50 tour credit: Olivia V. joined Past Lives."
        assert "tab=payouts" in bell.url

    def it_tells_the_new_member_nothing(django_capture_on_commit_callbacks):
        _tour()
        member = _linked("olivia.v@example.com", status=Member.Status.INVITED, join_date=None)
        _join(member, django_capture_on_commit_callbacks)

        assert not Notification.objects.filter(user=member.user).exists()

    def it_skips_an_earner_with_no_login(django_capture_on_commit_callbacks):
        _tour(guide=MemberFactory())
        _join(_invited(), django_capture_on_commit_callbacks)

        assert TourCredit.objects.count() == 1
        assert not EventDelivery.objects.filter(event_key="billing.tour_credit_earned").exists()


def describe_full_name_matches():
    @pytest.mark.parametrize(
        ("one", "other"),
        [
            ("Olivia Vantongeren", "olivia vantongeren"),
            ("Vantongeren, Olivia", "Olivia Vantongeren"),
            ("Olivia Mae Vantongeren", "Olivia Vantongeren"),
            ("José Núñez", "Jose Nunez"),
        ],
    )
    def it_matches_the_same_first_and_last_name(one, other):
        assert full_name_matches(one, other)

    @pytest.mark.parametrize(
        ("one", "other"),
        [("Olivia", "Olivia Vantongeren"), ("Olivia V", "Olivia Vantongeren"), ("Olivia Smith", "Olivia Jones")],
    )
    def it_never_matches_a_first_name_alone_or_another_last_name(one, other):
        assert not full_name_matches(one, other)


def describe_phone_digits():
    def it_keeps_the_last_ten_digits():
        assert phone_digits("+1 (503) 555-0142") == phone_digits("503.555.0142") == "5035550142"

    def it_drops_a_number_too_short_to_be_a_phone():
        assert phone_digits("555-0142") == ""


def describe_tours_count_until():
    def _at(day: date, hour: int = 0) -> datetime:
        return timezone.make_aware(datetime.combine(day, time(hour)))

    def it_is_the_end_of_the_join_day_when_that_is_later():
        member = MemberFactory.build(join_date=date(2026, 12, 1), became_member_at=_at(date(2026, 12, 1)))

        assert tours_count_until(member) == _at(date(2026, 12, 2))

    def it_is_the_moment_they_became_a_member_when_that_is_later():
        member = MemberFactory.build(join_date=date(2026, 12, 1), became_member_at=_at(date(2026, 12, 9), 15))

        assert tours_count_until(member) == _at(date(2026, 12, 9), 15)

    def it_is_the_end_of_the_join_day_for_a_row_not_yet_stamped():
        member = MemberFactory.build(join_date=date(2026, 12, 1), became_member_at=None)

        assert tours_count_until(member) == _at(date(2026, 12, 2))

    def it_is_the_stamp_with_no_join_date_once_tours_began():
        member = MemberFactory.build(join_date=None, became_member_at=_at(TOURS_BEGAN, 9))

        assert tours_count_until(member) == _at(TOURS_BEGAN, 9)

    @pytest.mark.parametrize("stamp", [None, datetime(2025, 6, 1, tzinfo=UTC)])
    def it_is_unknown_with_no_join_date_and_an_early_or_no_stamp(stamp):
        member = MemberFactory.build(join_date=None, became_member_at=stamp)

        assert tours_count_until(member) is None

    def it_never_counts_a_tour_that_started_after_they_joined(django_capture_on_commit_callbacks):
        member = _invited()
        _tour(starts_at=timezone.now() + timedelta(hours=1), ends_at=timezone.now() + timedelta(hours=2))
        _join(member, django_capture_on_commit_callbacks)

        assert not TourCredit.objects.exists()

    def it_credits_nobody_for_a_long_time_member_with_no_join_date():
        member = _invited(status=Member.Status.ACTIVE, join_date=None)
        Member.objects.filter(pk=member.pk).update(became_member_at=datetime(2024, 3, 1, tzinfo=UTC))
        member.refresh_from_db()
        _tour()

        assert due_credits(member) == []
