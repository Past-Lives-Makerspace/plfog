"""When class posts go up and how their boosts run (#1457)."""

from __future__ import annotations

import datetime

import pytest

from social import schedule

D = datetime.date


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

    def it_refuses_a_last_run_before_the_first():
        with pytest.raises(ValueError):
            schedule.single_class_plan(D(2027, 1, 9), D(2027, 1, 2))


def describe_catalog_plan():
    def it_posts_a_week_before_the_first_and_boosts_through_the_month_at_two_dollars():
        plan = schedule.catalog_plan(2027, 1)
        assert plan.post_on == D(2026, 12, 25)
        assert plan.boost_ends_on == D(2027, 1, 31)
        assert plan.boost_days == 38
        assert plan.boost_budget_cents == 7600

    def it_knows_february_is_short():
        assert schedule.catalog_plan(2027, 2).boost_ends_on == D(2027, 2, 28)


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
    @pytest.mark.parametrize(
        ("day", "hour"),
        [
            (D(2027, 1, 4), 19),
            (D(2027, 1, 5), 17),
            (D(2027, 1, 6), 12),
            (D(2027, 1, 7), 9),
            (D(2027, 1, 8), 21),
            (D(2027, 1, 9), 21),
            (D(2027, 1, 10), 21),
        ],
    )
    def it_gives_each_weekday_its_researched_hour(day, hour):
        assert schedule.best_post_time(day) == datetime.time(hour, 0)
