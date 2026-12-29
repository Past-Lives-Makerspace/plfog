"""The Tours page's Leaderboard tab (#1711): counts, date bounds, sort, the gate and the empty state."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from django.http import QueryDict
from django.urls import reverse
from django.utils import timezone

from billing.models import TourCredit
from billing.spec.financials import give_financials
from hub.growth import DateRange
from membership.models import Member
from tests.membership.factories import MemberFactory
from tests.tours.conftest import make_guide, make_limited_guide, signed_in
from tests.tours.factories import TourBookingFactory, local
from tours.booking import TourBooking
from tours.leaderboard import LeaderboardForm, leaderboard, preset_range

pytestmark = pytest.mark.django_db

URL = reverse("tours:leaderboard")
DECEMBER = DateRange(date(2026, 12, 1), date(2026, 12, 31))
#: After every seeded December tour, so each is a past tour.
NOW = timezone.make_aware(datetime(2027, 2, 1, 12, 0))


def _given(guide: Member, when: datetime, status: str = TourBooking.Status.ATTENDED) -> TourBooking:
    return TourBookingFactory(guide=guide, starts_at=when, status=status)


def _joined_at(day: date, hour: int = 12) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(hour)))


def _credit(earner: Member, kind: str, joined: datetime | None) -> TourCredit:
    new_member = MemberFactory(full_legal_name="Nova Newcomer")
    Member.objects.filter(pk=new_member.pk).update(became_member_at=joined)
    return TourCredit.objects.create(
        kind=kind,
        earner=earner,
        new_member=new_member,
        matched_by=TourCredit.MatchedBy.EMAIL,
        origin=TourCredit.Origin.JOINED,
    )


def _form(today: date, **params: str) -> LeaderboardForm:
    data = QueryDict(mutable=True)
    data.update(params)
    form = LeaderboardForm(data, today=today)
    form.is_valid()
    return form


def describe_preset_range():
    def it_spans_this_month_from_the_first_to_the_last_day():
        assert preset_range("month", date(2028, 2, 14)) == DateRange(date(2028, 2, 1), date(2028, 2, 29))

    def it_ends_december_on_the_31st():
        assert preset_range("month", date(2026, 12, 14)) == DECEMBER

    def it_takes_last_month_back_across_a_new_year():
        assert preset_range("last-month", date(2027, 1, 3)) == DECEMBER

    def it_takes_last_month_within_a_year():
        assert preset_range("last-month", date(2026, 12, 14)) == DateRange(date(2026, 11, 1), date(2026, 11, 30))

    def it_spans_the_whole_calendar_year():
        assert preset_range("year", date(2026, 6, 1)) == DateRange(date(2026, 1, 1), date(2026, 12, 31))

    def it_has_no_bounds_for_all_time():
        assert preset_range("all", date(2026, 6, 1)) is None

    def it_refuses_custom_which_names_no_days():
        with pytest.raises(KeyError):
            preset_range("custom", date(2026, 6, 1))


def describe_LeaderboardForm():
    today = date(2026, 12, 14)

    def it_defaults_to_this_month():
        form = _form(today)
        assert form.selection().preset == "month"
        assert form.selection().rng == DECEMBER
        assert form["date_from"].value() == "2026-12-01"

    def it_reads_a_custom_from_and_to():
        selection = _form(today, range="custom", date_from="2026-03-02", date_to="2026-03-09").selection()
        assert selection.preset == "custom"
        assert selection.rng == DateRange(date(2026, 3, 2), date(2026, 3, 9))
        assert selection.label == "Mar 2, 2026 to Mar 9, 2026"

    def it_treats_dates_without_a_chip_as_custom():
        assert _form(today, date_from="2026-03-02", date_to="2026-03-09").selection().preset == "custom"

    def it_refuses_to_before_from_and_falls_back_to_this_month():
        form = _form(today, range="custom", date_from="2026-03-09", date_to="2026-03-02")
        assert form.errors["date_to"] == ["To is before From. Pick a later day."]
        assert form.selection().rng == DECEMBER

    def it_asks_for_a_missing_custom_day():
        form = _form(today, range="custom", date_from="2026-03-09")
        assert form.errors["date_to"] == ["Pick a day."]
        assert form.selection().preset == "month"

    def it_falls_back_on_an_unknown_chip():
        assert _form(today, range="decade").selection().preset == "month"

    def it_leaves_the_days_blank_for_all_time():
        form = _form(today, range="all")
        assert form.selection().rng is None
        assert form.selection().label == "Every tour and credit so far"
        assert form["date_from"].value() == ""


def describe_leaderboard():
    def it_counts_tours_given_joins_referrals_and_earnings_per_member():
        guide = make_guide(full_legal_name="Gina Guide")
        _given(guide, local(date(2026, 12, 3), 10))
        _given(guide, local(date(2026, 12, 3), 10))  # a second party on the same tour
        _given(guide, local(date(2026, 12, 9), 14))
        _credit(guide, TourCredit.Kind.TOUR, _joined_at(date(2026, 12, 5)))
        _credit(guide, TourCredit.Kind.REFERRAL, _joined_at(date(2026, 12, 6)))
        _credit(guide, TourCredit.Kind.REFERRAL, _joined_at(date(2026, 12, 7)))
        (row,) = leaderboard(DECEMBER, NOW).rows
        assert (row.member, row.tours, row.joined, row.referrals, row.earned_cents) == (guide, 2, 1, 2, 15000)

    def it_counts_only_attended_tours():
        guide = make_guide()
        for status in (TourBooking.Status.NO_SHOW, TourBooking.Status.CANCELLED, TourBooking.Status.BOOKED):
            _given(guide, local(date(2026, 12, 3), 10), status=status)
        assert leaderboard(DECEMBER, NOW).rows[0].tours == 0

    def it_counts_tours_on_the_first_and_last_day_of_the_month_only():
        guide = make_guide()
        _given(guide, local(date(2026, 12, 1), 0))
        _given(guide, local(date(2026, 12, 31), 23, 30))
        _given(guide, local(date(2026, 11, 30), 23, 30))
        _given(guide, local(date(2027, 1, 1), 0))
        assert leaderboard(DECEMBER, NOW).rows[0].tours == 2

    def it_counts_credits_by_the_day_the_new_member_joined():
        guide = make_guide()
        _credit(guide, TourCredit.Kind.TOUR, timezone.make_aware(datetime(2026, 12, 1, 0, 0)))
        _credit(guide, TourCredit.Kind.TOUR, timezone.make_aware(datetime(2026, 12, 31, 23, 59)))
        _credit(guide, TourCredit.Kind.TOUR, timezone.make_aware(datetime(2026, 11, 30, 23, 59)))
        _credit(guide, TourCredit.Kind.TOUR, timezone.make_aware(datetime(2027, 1, 1, 0, 0)))
        assert leaderboard(DECEMBER, NOW).rows[0].joined == 2

    def it_counts_everything_for_all_time():
        guide = make_guide()
        _given(guide, local(date(2025, 4, 1), 10))
        _given(guide, local(date(2026, 12, 3), 10))
        _credit(guide, TourCredit.Kind.TOUR, _joined_at(date(2025, 4, 2)))
        row = leaderboard(None, NOW).rows[0]
        assert (row.tours, row.joined) == (2, 1)

    def it_sorts_by_tours_then_earned_then_name_with_zeros_last():
        zed = make_limited_guide(full_legal_name="Zed Zero", preferred_name="")
        ivy = make_limited_guide(full_legal_name="Ivy Idle", preferred_name="")
        busy = make_guide(full_legal_name="Bo Busy")
        earner = make_guide(full_legal_name="Eli Earner")
        plain = make_guide(full_legal_name="Abe Also")
        _given(busy, local(date(2026, 12, 3), 10))
        _given(busy, local(date(2026, 12, 4), 10))
        _given(earner, local(date(2026, 12, 5), 10))
        _given(plain, local(date(2026, 12, 6), 10))
        _credit(earner, TourCredit.Kind.TOUR, _joined_at(date(2026, 12, 7)))
        assert [row.member for row in leaderboard(DECEMBER, NOW).rows] == [busy, earner, plain, ivy, zed]

    def it_lists_a_non_guide_only_with_something_in_the_dates():
        referrer = MemberFactory(full_legal_name="Rae Referrer")
        MemberFactory(full_legal_name="Nil Nothing")
        _credit(referrer, TourCredit.Kind.REFERRAL, _joined_at(date(2026, 12, 5)))
        _credit(referrer, TourCredit.Kind.REFERRAL, _joined_at(date(2026, 10, 5)))
        assert [
            row.member
            for row in leaderboard(DECEMBER, NOW).rows
            if row.member.full_legal_name in {"Rae Referrer", "Nil Nothing"}
        ] == [referrer]
        assert all(
            row.member != referrer for row in leaderboard(DateRange(date(2026, 11, 1), date(2026, 11, 30)), NOW).rows
        )

    def it_is_empty_when_nothing_happened_in_the_dates():
        guide = make_guide()
        _given(guide, local(date(2026, 10, 3), 10))
        board = leaderboard(DECEMBER, NOW)
        assert [row.member for row in board.rows] == [guide]
        assert board.is_empty

    def it_reads_the_board_in_four_queries_however_many_guides(django_assert_num_queries):
        for name in ("Ana One", "Ben Two", "Cy Three", "Di Four"):
            guide = make_guide(full_legal_name=name)
            _given(guide, local(date(2026, 12, 3), 10))
            _credit(guide, TourCredit.Kind.TOUR, _joined_at(date(2026, 12, 5)))
        with django_assert_num_queries(4):
            rows = leaderboard(DECEMBER, NOW).rows
            assert [row.member.staff_label for row in rows]


def describe_tours_to_mark():
    def it_counts_a_guides_past_tours_still_booked_whatever_the_dates():
        guide = make_guide()
        _given(guide, local(date(2026, 10, 3), 10), status=TourBooking.Status.BOOKED)
        _given(guide, local(date(2026, 12, 3), 10), status=TourBooking.Status.BOOKED)
        _given(guide, local(date(2026, 12, 3), 10), status=TourBooking.Status.BOOKED)  # a second party: one row each
        (row,) = leaderboard(DECEMBER, NOW).rows
        assert (row.to_mark, row.tours) == (3, 0)

    def it_leaves_out_marked_requested_cancelled_and_coming_tours():
        guide = make_guide()
        for status in (
            TourBooking.Status.ATTENDED,
            TourBooking.Status.NO_SHOW,
            TourBooking.Status.PENDING,
            TourBooking.Status.CANCELLED,
        ):
            _given(guide, local(date(2026, 12, 3), 10), status=status)
        _given(guide, local(date(2027, 3, 1), 10), status=TourBooking.Status.BOOKED)
        assert leaderboard(DECEMBER, NOW).rows[0].to_mark == 0

    def it_lists_a_former_guide_with_tours_to_mark_and_is_not_empty():
        former = MemberFactory(full_legal_name="Fay Former")
        _given(former, local(date(2026, 10, 3), 10), status=TourBooking.Status.BOOKED)
        board = leaderboard(DECEMBER, NOW)
        assert [(row.member, row.to_mark) for row in board.rows] == [(former, 1)]
        assert not board.is_empty


def describe_tour_leaderboard_view():
    def it_shows_the_tab_after_past_to_a_guide(guide):
        html = signed_in(guide).get(reverse("tours:past")).content.decode()
        assert html.index('data-tours-tab="past"') < html.index('data-tours-tab="leaderboard"')

    def it_shows_this_months_rows_to_a_guide(guide):
        _given(guide, local(timezone.localdate().replace(day=1), 10))
        _credit(guide, TourCredit.Kind.TOUR, timezone.now())
        response = signed_in(guide).get(URL)
        assert response.status_code == 200
        html = response.content.decode()
        assert 'aria-current="page" data-tours-tab="leaderboard"' in html
        assert f'data-leaderboard-row="{guide.pk}"' in html
        assert "data-tours>1<" in html
        assert "data-earned>$50<" in html
        assert 'aria-current="true">This Month</a>' in html

    def it_links_everyone_to_their_payouts_but_only_a_holder_of_financials_to_credits(guide, admin):
        guide_html = signed_in(guide).get(URL).content.decode()
        admin_html = signed_in(admin).get(URL).content.decode()
        give_financials(admin.user)
        holder_html = signed_in(admin).get(URL).content.decode()
        assert "data-leaderboard-payouts" in guide_html
        assert "data-leaderboard-credits" not in guide_html
        assert "data-leaderboard-credits" not in admin_html  # an admin without Financials cannot settle one
        assert "data-leaderboard-payouts" in admin_html
        assert f"{reverse('billing_admin_dashboard')}?tab=credits" in holder_html

    def it_shows_the_empty_state_for_dates_with_nothing(guide):
        html = (
            signed_in(guide)
            .get(URL, {"range": "custom", "date_from": "2020-01-01", "date_to": "2020-01-31"})
            .content.decode()
        )
        assert "No tours in these dates. Pick different dates." in html
        assert "data-leaderboard-table" not in html
        assert "data-leaderboard-links" in html

    def it_lets_a_limited_guide_in(db):
        assert signed_in(make_limited_guide()).get(URL).status_code == 200

    def it_refuses_a_member_who_gives_no_tours(plain):
        assert signed_in(plain).get(URL).status_code == 403

    def it_sends_a_signed_out_visitor_to_sign_in(client):
        response = client.get(URL)
        assert response.status_code == 302
        assert "login" in response["Location"]

    def it_links_tours_to_mark_to_the_past_tab_for_that_guide(guide):
        _given(guide, timezone.now() - timedelta(days=1), status=TourBooking.Status.BOOKED)
        html = signed_in(guide).get(URL).content.decode()
        assert f'href="{reverse("tours:past")}?guide={guide.pk}"' in html
        assert 'data-to-mark="1">1 to mark</a>' in html

    def it_hides_from_and_to_until_custom_is_picked(guide):
        html = signed_in(guide).get(URL).content.decode()
        assert 'x-show="custom" x-cloak data-leaderboard-dates' in html
        custom = signed_in(guide).get(URL, {"range": "custom", "date_from": "2026-03-02", "date_to": "2026-03-09"})
        assert 'x-show="custom" data-leaderboard-dates' in custom.content.decode()

    def it_shows_a_bad_custom_range_error_and_this_month(guide):
        html = (
            signed_in(guide)
            .get(URL, {"range": "custom", "date_from": "2026-03-09", "date_to": "2026-03-02"})
            .content.decode()
        )
        assert "To is before From. Pick a later day." in html
