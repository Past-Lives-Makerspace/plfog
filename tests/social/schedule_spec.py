"""When class posts go up and how their boosts run (#1457)."""

from __future__ import annotations

import datetime

import pytest

from social import schedule

D = datetime.date
DT = datetime.datetime
UTC = datetime.UTC


def describe_single_class_plan():
    def it_posts_ten_days_ahead_and_boosts_at_a_dollar_fifty_to_the_eve_of_the_class():
        plan = schedule.single_class_plan(D(2027, 1, 13))
        assert plan.post_on == D(2027, 1, 3)
        assert (plan.boost_starts_on, plan.boost_ends_on) == (D(2027, 1, 3), D(2027, 1, 12))
        assert plan.boost_days == 10
        assert plan.boost_budget_cents == 1500

    def it_promotes_every_run_of_a_class_sold_twice():
        plan = schedule.single_class_plan(D(2027, 1, 9), D(2027, 1, 23))
        assert plan.post_on == D(2026, 12, 30)
        assert plan.boost_ends_on == D(2027, 1, 22)
        assert plan.boost_budget_cents == 24 * 150

    def it_stops_boosting_the_day_a_48_hour_cutoff_closes_registration():
        # Jan 13, 3:30 PM, closes 48 hours ahead: Jan 11, 3:30 PM. Nobody can sign up on Jan 12.
        plan = schedule.single_class_plan(D(2027, 1, 13), registration_closes_at=DT(2027, 1, 11, 15, 30))
        assert plan.boost_ends_on == D(2027, 1, 11)
        assert plan.boost_budget_cents == 9 * 150

    def it_skips_a_closing_day_registration_leaves_before_noon():
        # Dec 16, 6 PM, 36 hours: closes Dec 15, 6 AM, so Dec 15 is not worth paying for.
        plan = schedule.single_class_plan(D(2026, 12, 16), registration_closes_at=DT(2026, 12, 15, 6, 0))
        assert plan.boost_ends_on == D(2026, 12, 14)

    def it_counts_a_utc_closing_time_in_pacific():
        # 06:00 UTC on Dec 11 is 10 PM Pacific on Dec 10: the boost ends Dec 10, not Dec 11.
        closes = DT(2026, 12, 11, 6, 0, tzinfo=UTC)
        assert schedule.single_class_plan(D(2026, 12, 12), registration_closes_at=closes).boost_ends_on == D(
            2026, 12, 10
        )

    def it_boosts_a_class_with_no_cutoff_to_the_eve_of_its_last_run():
        assert schedule.single_class_plan(D(2027, 1, 9), D(2027, 1, 23)).boost_ends_on == D(2027, 1, 22)

    def it_refuses_a_last_run_before_the_first():
        with pytest.raises(ValueError):
            schedule.single_class_plan(D(2027, 1, 9), D(2027, 1, 2))


def describe_catalog_plan():
    def it_posts_a_week_before_the_first_and_stops_the_day_before_the_next_catalog_goes_up():
        plan = schedule.catalog_plan(2027, 2)
        assert plan.post_on == D(2027, 1, 25)
        assert plan.boost_ends_on == D(2027, 2, 21)  # March's catalog goes up Feb 22
        assert plan.boost_days == 28
        assert plan.boost_budget_cents == 5600

    def it_knows_february_is_short():
        assert schedule.catalog_plan(2027, 2).boost_ends_on == D(2027, 2, 21)  # March's goes up Feb 22

    def it_stops_when_the_months_last_class_worth_boosting_closes():
        # December 2026: the Dec 19 classes close Dec 17 at 10 PM; Sushi on the 30th has one seat left.
        plan = schedule.catalog_plan(2026, 12, last_class_closes_at=DT(2026, 12, 17, 22, 0))
        assert plan.boost_ends_on == D(2026, 12, 17)

    def it_never_outruns_the_next_catalog_even_for_a_late_class():
        plan = schedule.catalog_plan(2026, 12, last_class_closes_at=DT(2026, 12, 29, 18, 0))
        assert plan.boost_ends_on == D(2026, 12, 22)  # January's goes up Dec 23


def describe_catalog_post_day():
    # MARKETING, 2026-12-13: the catalog post goes up the same day as the catalog email. Start a week
    # before the 1st and step back past weekends and the year-end days nobody reads email.
    @pytest.mark.parametrize(
        ("year", "month", "day"),
        [
            (2027, 1, D(2026, 12, 23)),  # Dec 25 is Christmas, Dec 24 Christmas Eve
            (2027, 2, D(2027, 1, 25)),
            (2027, 3, D(2027, 2, 22)),
            (2027, 4, D(2027, 3, 25)),
            (2027, 5, D(2027, 4, 23)),  # Apr 24 is a Saturday
            (2027, 6, D(2027, 5, 25)),
            (2027, 8, D(2027, 7, 23)),  # Jul 25 is a Sunday, Jul 24 a Saturday
        ],
    )
    def it_goes_up_a_week_before_the_first_or_the_weekday_before_that(year, month, day):
        assert schedule.catalog_post_day(year, month) == day

    def it_never_lands_on_a_weekend_or_a_year_end_holiday():
        for year in (2026, 2027, 2028, 2029):
            for month in range(1, 13):
                day = schedule.catalog_post_day(year, month)
                assert day.weekday() < 5 and (day.month, day.day) not in schedule.CATALOG_SKIP_DAYS


def describe_worth_boosting():
    @pytest.mark.parametrize(("seats", "boost"), [(None, True), (0, False), (1, True), (2, True), (6, True)])
    def it_boosts_every_class_with_a_seat_left_and_never_a_full_one(seats, boost):
        assert schedule.worth_boosting(seats) is boost


def describe_plan():
    def it_never_boosts_for_less_than_the_posting_day():
        plan = schedule._plan(D(2027, 1, 5), D(2027, 1, 1), 150)
        assert (plan.boost_ends_on, plan.boost_days, plan.boost_budget_cents) == (D(2027, 1, 5), 1, 150)


def describe_replan():
    def it_squeezes_the_same_budget_into_fewer_days_when_a_post_goes_up_late():
        ideal = schedule.single_class_plan(D(2027, 1, 13))  # $15 over Jan 3-12
        late = schedule.replan(D(2027, 1, 8), ideal)
        assert (late.boost_starts_on, late.boost_ends_on, late.boost_days) == (D(2027, 1, 8), D(2027, 1, 12), 5)
        assert late.boost_budget_cents == 1500
        assert late.cents_per_day == 300

    def it_spreads_it_thinner_when_a_post_goes_up_early():
        ideal = schedule.single_class_plan(D(2027, 1, 13))
        early = schedule.replan(D(2026, 12, 29), ideal)
        assert early.boost_days == 15 and early.cents_per_day == 100

    def it_still_boosts_on_the_day_a_post_goes_up_after_the_rule_ends():
        ideal = schedule.single_class_plan(D(2027, 1, 13))
        after = schedule.replan(D(2027, 1, 20), ideal)
        assert (after.boost_starts_on, after.boost_ends_on, after.boost_budget_cents) == (
            D(2027, 1, 20),
            D(2027, 1, 20),
            1500,
        )


def describe_best_post_time():
    @pytest.mark.parametrize("day", [D(2027, 1, 4) + datetime.timedelta(days=n) for n in range(7)])
    def it_posts_at_noon_every_weekday_where_our_followers_peak(day):
        """Our own Instagram Insights (Morlock, 2026-12-05): the 12 PM block leads on every weekday."""
        assert schedule.best_post_time(day) == datetime.time(12, 0)


def describe_boost_spend_in_month():
    def it_counts_each_day_of_a_boost_in_the_month_it_is_spent():
        # $62 over Dec 25 - Jan 24 (31 days, $2/day): 7 days in December, 24 in January.
        boost = (6200, D(2026, 12, 25), D(2027, 1, 24))
        assert schedule.boost_spend_in_month([boost], 2026, 12) == 1400
        assert schedule.boost_spend_in_month([boost], 2027, 1) == 4800

    def it_adds_up_every_boost_and_ignores_other_months():
        boosts = [(1500, D(2027, 1, 3), D(2027, 1, 12)), (1500, D(2027, 2, 3), D(2027, 2, 12))]
        assert schedule.boost_spend_in_month(boosts, 2027, 1) == 1500

    def it_spends_nothing_with_no_boosts():
        assert schedule.boost_spend_in_month([], 2027, 1) == 0


def describe_rules():
    def it_says_the_numbers_the_calendar_uses():
        text = " ".join(rule.text for rule in schedule.rules())
        assert f"{schedule.SINGLE_CLASS_LEAD_DAYS} days before" in text
        assert "$1.50 a day" in text and "$2.00 a day" in text
        assert "last seats" in text and "full class" in text

    def it_names_every_rule_once():
        names = [rule.name for rule in schedule.rules()]
        assert len(names) == len(set(names)) == 7


def describe_post_times():
    def it_lists_the_week_monday_first():
        times = schedule.post_times()
        assert [day for day, _ in times][:2] == ["Monday", "Tuesday"]
        assert times[2] == ("Wednesday", datetime.time(12, 0))


def describe_repeat_plan():
    """A class run on single days: a post every 14 days while a date is ahead, each boosted only until the next (#1551)."""

    def it_counts_the_post_days_from_the_first_date_while_one_is_ahead():
        first = datetime.date(2031, 3, 20)
        assert schedule.repeat_post_days(first, first + datetime.timedelta(days=28)) == [
            datetime.date(2031, 3, 10),
            datetime.date(2031, 3, 24),
            datetime.date(2031, 4, 7),
        ]
        assert schedule.repeat_post_days(first, first) == [datetime.date(2031, 3, 10)]

    def it_boosts_until_the_next_post_the_day_before_the_last_date_or_registration_closing():
        post_on = datetime.date(2031, 3, 10)
        far = datetime.date(2031, 5, 1)
        assert schedule.repeat_plan(post_on, far).boost_ends_on == datetime.date(2031, 3, 23)
        assert schedule.repeat_plan(post_on, datetime.date(2031, 3, 15)).boost_ends_on == datetime.date(2031, 3, 14)
        closes = datetime.datetime(2031, 3, 12, 9, 0, tzinfo=schedule.PACIFIC)
        plan = schedule.repeat_plan(post_on, far, closes)
        assert (plan.boost_starts_on, plan.boost_ends_on) == (post_on, datetime.date(2031, 3, 11))
        assert plan.boost_budget_cents == 2 * schedule.SINGLE_CLASS_BOOST_CENTS_PER_DAY
