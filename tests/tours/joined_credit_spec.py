"""Someone from this tour joined (#1711): an admin records the tour guide's $50 credit for a joiner nobody named."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.urls import reverse
from django.utils import timezone
from factory.django import mute_signals

from billing.models import TourCredit
from billing.tour_credits import TourCreditRefusedError, credit_tour_by_admin, recent_joiners
from core.models import Notification
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, signed_in
from tests.tours.factories import TourBookingFactory
from tours.models import TourBooking

pytestmark = pytest.mark.django_db


def _with_login(member: Member) -> Member:
    with mute_signals(post_save):
        member.user = User.objects.create_user(username=f"member_{member.pk}", email=f"m{member.pk}@example.com")
    member.save(update_fields=["user"])
    return member


def _tour(guide: Member | None = None, **fields: Any) -> TourBooking:
    """A party of two on a tour two days ago, marked attended."""
    started = timezone.now() - timedelta(days=2)
    defaults: dict[str, Any] = {
        "guide": guide if guide is not None else _with_login(make_guide(full_legal_name="Gale Guide")),
        "starts_at": started,
        "ends_at": started + timedelta(hours=1),
        "status": TourBooking.Status.ATTENDED,
        "visitor_name": "Vera Visitor",
    }
    return TourBookingFactory(**{**defaults, **fields})


def _joiner(**fields: Any) -> Member:
    """The guest nobody named, Active since just now."""
    return MemberFactory(**{"full_legal_name": "Juno Joiner", "preferred_name": "", "join_date": None, **fields})


def describe_credit_tour_by_admin():
    def it_records_one_tour_credit_for_the_guide_naming_the_member_and_tour():
        tour, joiner = _tour(), _joiner()
        credit = credit_tour_by_admin(tour, joiner)
        assert (credit.kind, credit.earner, credit.new_member, credit.tour, credit.amount_cents) == (
            TourCredit.Kind.TOUR,
            tour.guide,
            joiner,
            tour,
            5000,
        )
        assert (credit.origin, credit.matched_by) == (TourCredit.Origin.ADMIN, TourCredit.MatchedBy.ADMIN)

    def it_tells_the_guide_as_a_matched_credit_does():
        tour = _tour()
        credit_tour_by_admin(tour, _joiner())
        bell = Notification.objects.get(user=tour.guide.user)
        assert bell.body == "You earned a $50 tour credit: Juno J. joined Past Lives."

    def it_refuses_a_second_tour_credit_for_the_same_member():
        joiner = _joiner()
        credit_tour_by_admin(_tour(), joiner)
        with pytest.raises(TourCreditRefusedError, match="Juno Joiner already has a tour credit."):
            credit_tour_by_admin(_tour(), joiner)
        assert TourCredit.objects.count() == 1

    def it_refuses_when_the_unique_constraint_loses_a_race(monkeypatch):
        tour, joiner = _tour(), _joiner()
        TourCredit.objects.create(
            kind=TourCredit.Kind.TOUR,
            earner=tour.guide,
            new_member=joiner,
            tour=tour,
            matched_by=TourCredit.MatchedBy.EMAIL,
            origin=TourCredit.Origin.JOINED,
        )
        real_filter = TourCredit.objects.filter
        monkeypatch.setattr(TourCredit.objects, "filter", lambda **kw: real_filter(pk=-1))
        with pytest.raises(TourCreditRefusedError, match="already has a tour credit"):
            credit_tour_by_admin(tour, joiner)

    def it_refuses_someone_who_was_a_member_before_the_tour():
        long_ago = timezone.now() - timedelta(days=30)
        joiner = _joiner(join_date=timezone.localdate(long_ago))
        Member.objects.filter(pk=joiner.pk).update(became_member_at=long_ago)
        joiner.refresh_from_db()
        with pytest.raises(TourCreditRefusedError, match="Juno Joiner was a member before this tour."):
            credit_tour_by_admin(_tour(), joiner)

    def it_refuses_someone_whose_email_is_on_a_former_row():
        joiner = _joiner(_pre_signup_email="juno@example.com")
        MemberFactory(status=Member.Status.FORMER, _pre_signup_email="juno@example.com")
        with pytest.raises(TourCreditRefusedError, match="was a member before"):
            credit_tour_by_admin(_tour(), joiner)

    def it_refuses_someone_who_has_not_joined():
        joiner = _joiner(status=Member.Status.INVITED)
        with pytest.raises(TourCreditRefusedError, match="Juno Joiner has not joined yet."):
            credit_tour_by_admin(_tour(), joiner)

    def it_refuses_a_tour_not_marked_attended():
        with pytest.raises(TourCreditRefusedError, match="Mark this tour Attended first."):
            credit_tour_by_admin(_tour(status=TourBooking.Status.BOOKED), _joiner())

    def it_refuses_a_tour_with_no_guide():
        tour = _tour()
        TourBooking.objects.filter(pk=tour.pk).update(guide=None)
        tour.refresh_from_db()
        with pytest.raises(TourCreditRefusedError, match="no guide"):
            credit_tour_by_admin(tour, _joiner())

    def it_refuses_the_guide_as_their_own_joiner():
        tour = _tour()
        with pytest.raises(TourCreditRefusedError, match="gave this tour"):
            credit_tour_by_admin(tour, tour.guide)


def describe_recent_joiners():
    def it_lists_members_who_joined_since_tours_began_by_name():
        later = MemberFactory(full_legal_name="Zia Zephyr", join_date=None)
        earlier = MemberFactory(full_legal_name="Abe Arrow", join_date=None)
        old = MemberFactory(full_legal_name="Old Timer", join_date=None)
        Member.objects.filter(pk=old.pk).update(became_member_at=timezone.now() - timedelta(days=400))
        MemberFactory(full_legal_name="Ina Invited", status=Member.Status.INVITED, join_date=None)
        names = [member.full_legal_name for member in recent_joiners()]
        assert names.index(earlier.full_legal_name) < names.index(later.full_legal_name)
        assert "Old Timer" not in names
        assert "Ina Invited" not in names


def describe_someone_from_this_tour_joined():
    def it_offers_the_item_and_the_member_pick_to_an_admin_on_an_attended_past_tour(admin):
        tour, joiner = _tour(), _joiner()
        html = signed_in(admin).get(reverse("tours:past")).content.decode()
        assert f'data-tour-joined="{tour.pk}"' in html
        assert f'id="tour-joined-member-{tour.pk}"' in html
        assert f'<option value="{joiner.pk}">Juno Joiner</option>' in html

    def it_offers_nothing_to_a_guide(guide):
        tour = _tour(guide=guide)
        html = signed_in(guide).get(reverse("tours:past")).content.decode()
        assert f'data-tour-joined="{tour.pk}"' not in html
        assert "tour-joined-member-" not in html

    def it_offers_no_item_on_a_tour_not_yet_attended(admin):
        tour = _tour(status=TourBooking.Status.BOOKED)
        html = signed_in(admin).get(reverse("tours:past")).content.decode()
        assert f'data-tour-joined="{tour.pk}"' not in html

    def it_records_the_credit_and_answers_with_the_row_and_a_toast(admin):
        tour, joiner = _tour(), _joiner()
        response = signed_in(admin).post(
            reverse("tours:booking_joined", args=[tour.pk]), {"member": joiner.pk}, HTTP_HX_REQUEST="true"
        )
        assert response.status_code == 200
        assert f'id="tour-booking-{tour.pk}"' in response.content.decode()
        assert "Juno Joiner joined from this tour" in response["HX-Trigger"]
        assert TourCredit.objects.get().new_member == joiner

    def it_shows_the_refusal_as_the_toast(admin):
        tour, joiner = _tour(), _joiner()
        credit_tour_by_admin(tour, joiner)
        response = signed_in(admin).post(
            reverse("tours:booking_joined", args=[tour.pk]), {"member": joiner.pk}, HTTP_HX_REQUEST="true"
        )
        assert "Juno Joiner already has a tour credit." in response["HX-Trigger"]
        assert TourCredit.objects.count() == 1

    def it_asks_for_a_member_when_none_is_picked(admin):
        tour = _tour()
        response = signed_in(admin).post(reverse("tours:booking_joined", args=[tour.pk]), {"member": ""})
        assert response.status_code == 302
        assert not TourCredit.objects.exists()

    def it_refuses_a_guide_with_a_403(guide):
        tour, joiner = _tour(guide=guide), _joiner()
        response = signed_in(guide).post(reverse("tours:booking_joined", args=[tour.pk]), {"member": joiner.pk})
        assert response.status_code == 403
        assert not TourCredit.objects.exists()

    def it_refuses_a_member_who_gives_no_tours(plain):
        tour, joiner = _tour(), _joiner()
        response = signed_in(plain).post(reverse("tours:booking_joined", args=[tour.pk]), {"member": joiner.pk})
        assert response.status_code == 403
