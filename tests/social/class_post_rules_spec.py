"""social.class_post_rules: what a class post still answers to once the portal draws none (#1946).

The wording cases are December 2026's real ones. Names are factory strings no changelog could contain
(STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.utils import timezone

from classes.factories import InstructorFactory
from classes.models import ClassOffering
from membership.models import MemberContact
from social import class_post_rules as rules
from social import schedule, tasks
from social.class_post_rules import Run, person, post_title, taught_by, time_range, when_line
from social.models import Submission, SubmissionStatusError
from tests.membership.factories import MemberFactory
from tests.social.class_runs import ahead, at, class_post, run, single_days
from tests.social.factories import make_post

D = datetime.date
S = Submission.Status


def describe_wording():
    def it_writes_times_with_one_meridiem_when_both_ends_share_it():
        day = D(2030, 1, 16)
        assert time_range(at(day, 15), at(day, 17)) == "3 to 5 PM"
        assert time_range(at(day, 18), at(day, 19)) == "6 to 7 PM"
        assert time_range(at(day, 10), at(day, 13)) == "10 AM to 1 PM"

    def it_writes_the_minutes_when_a_time_has_them():
        day = D(2030, 1, 16)
        half_past = datetime.datetime.combine(day, datetime.time(19, 30), tzinfo=at(day).tzinfo)
        assert time_range(at(day, 18), half_past) == "6 to 7:30 PM"

    def it_words_a_single_session_and_its_choices():
        assert when_line([Run((D(2026, 12, 16),), "6 to 7:30 PM")]) == "Wed Dec 16 · 6 to 7:30 PM"
        runs = [Run((D(2026, 12, 12),), "10 AM to 1 PM"), Run((D(2026, 12, 19),), "10 AM to 1 PM")]
        assert when_line(runs) == "Dec 12 or 19 · 10 AM to 1 PM"

    def it_words_a_two_day_class_and_a_weekly_series():
        days = [Run((D(2026, 12, 5), D(2026, 12, 6)), ""), Run((D(2026, 12, 19), D(2026, 12, 20)), "")]
        assert when_line(days) == "2-day class · Dec 5 to 6 or 19 to 20"
        series = [Run((D(2026, 12, 13), D(2026, 12, 20)), "3 to 5 PM")]
        assert when_line(series) == "2-week series · starts Sun Dec 13 · 3 to 5 PM"

    def it_counts_a_class_offered_three_times_and_words_other_sessions():
        three = [Run((D(2026, 12, d), D(2026, 12, d + 1)), "") for d in (5, 12, 19)]
        assert when_line(three) == "2-day class · offered 3 times in December"
        odd = [Run((D(2026, 12, 5), D(2026, 12, 8)), "")]
        assert when_line(odd) == "2-session class · Dec 5 & 8"
        longer = [Run((D(2026, 12, 5), D(2026, 12, 8), D(2026, 12, 12)), "")]
        assert when_line(longer) == "3-session class · Dec 5 to 12"
        many = [Run((D(2026, 12, d), D(2026, 12, d + 3)), "") for d in (1, 10, 20)]
        assert when_line(many) == "2-session class · offered 3 times in December"

    def it_spells_names_as_typed_with_capitals_for_an_all_lowercase_one():
        assert person(" Jacqueline  Sowell ") == "Jacqueline Sowell"
        assert person("dylan ") == "Dylan"
        assert taught_by("Dylan") == "Taught by Dylan"


def describe_post_title():
    """Dates an instructor typed into a class name never reach the dates line twice (#1551, AC5)."""

    JAN = [D(2027, 1, 1), D(2027, 1, 8), D(2027, 1, 15)]

    def it_drops_the_titles_dates_when_they_are_the_classs_own():
        assert post_title("Blacksmithing 101 with Glen 1-1, 1-8, 1-15", JAN) == "Blacksmithing 101 with Glen"
        assert post_title("Glimmer Glass - 6/5/26", [D(2026, 6, 5)]) == "Glimmer Glass"

    def it_keeps_number_pairs_that_are_not_all_its_dates():
        for title in ("Kids Wheel Ages 8-12, 13-15", "Youth Clay 6-9 & 10-12", "3D Glimmer Printing 101", "1-8, 1-15"):
            assert post_title(title, JAN + [D(2027, 8, 12)]) == title, title
        assert post_title("Glimmer Forge 1-1, 1-8, 1-22", JAN) == "Glimmer Forge 1-1, 1-8, 1-22"


@pytest.mark.django_db
def describe_the_posts_a_class_has():
    """A series gets a post a month; a class run on single days one every 14 days while a date is ahead."""

    def it_keys_a_series_by_its_month_and_reads_the_post_back():
        start = ahead(40)
        days = [start + datetime.timedelta(days=7 * week) for week in range(4)]
        offering = run(days, scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE)
        assert [p.key for p in rules.periods(offering.class_record)] == [f"month:{start:%Y-%m}"]
        built = rules.post_for(class_post(offering, f"month:{start:%Y-%m}"))
        assert built is not None and list(built.runs[0].days) == days
        assert (built.title, built.cost, built.lead, built.post_on) == ("Glimmerwick Torchcraft", "$60", offering, None)

    def it_keys_single_days_every_14_days_naming_the_dates_still_ahead():
        first = ahead(40)
        days = [first + datetime.timedelta(days=7 * week) for week in range(5)]
        offering = single_days(days)
        found = rules.periods(offering.class_record)
        post_days = [first - datetime.timedelta(days=10) + datetime.timedelta(days=14 * k) for k in range(3)]
        assert [p.key for p in found] == [f"every14:{day.isoformat()}" for day in post_days]
        assert [p.post_on for p in found] == post_days
        assert rules.periods(offering.class_record, today=days[-1] + datetime.timedelta(days=1)) == []
        assert post_days[0] + datetime.timedelta(days=schedule.REPEAT_EVERY_DAYS) == post_days[1]

    def it_reads_a_post_filed_before_keys_through_its_run():
        day = ahead(40).replace(day=10)
        offering = run([day, day + datetime.timedelta(days=1)])
        legacy = make_post(class_offering=offering, plan_kind=Submission.PlanKind.SINGLE, plan_month=day.replace(day=1))
        built = rules.post_for(legacy)
        assert built is not None and built.runs[0].days[0] == day

    def it_reads_nothing_for_a_members_own_post_or_a_key_its_class_no_longer_has():
        assert rules.post_for(make_post()) is None
        offering = run([ahead(40)])
        assert rules.post_for(class_post(offering, "month:2001-01")) is None


@pytest.mark.django_db
def describe_the_runs_a_deleted_post_stood_for():
    """#1841: a post its member deletes keeps the runs only it stood for (``runs_only_in``)."""

    def it_names_every_run_of_its_period():
        start = ahead(40).replace(day=3)
        offering = run([start, start + datetime.timedelta(days=1)])
        post = class_post(offering, f"month:{start:%Y-%m}")
        assert rules.runs_only_in(post) == [offering.pk]
        post.remember_runs()
        assert Submission.objects.get(pk=post.pk).deleted_run_ids == [offering.pk]

    def it_leaves_out_runs_a_post_still_waiting_names_but_keeps_its_own_lead():
        first = ahead(40)
        offering = single_days([first + datetime.timedelta(days=7 * week) for week in range(3)])
        keys = [p.key for p in rules.periods(offering.class_record)]
        runs = [[row[1].pk for row in p.rows] for p in rules.periods(offering.class_record)]
        earlier = class_post(offering, keys[0])
        class_post(offering, keys[1], status=S.INBOX)
        assert rules.runs_only_in(earlier) == sorted(set(runs[0]) - set(runs[1]) | {runs[0][0]})

    def it_falls_back_to_its_run_and_month_when_its_period_is_gone():
        day = ahead(40).replace(day=10)
        offering = run([day])
        post = class_post(offering, "month:2001-01", plan_month=day.replace(day=1))
        assert rules.runs_only_in(post) == [offering.pk]

    def it_names_nothing_for_a_post_with_no_class():
        assert rules.runs_only_in(make_post()) == []


@pytest.mark.django_db
def describe_what_the_auto_poster_checks():
    """AC10 of #1551 and the #1570 review: a full class, or one with no public date left, is never posted."""

    def _post_for(offering: ClassOffering, day: datetime.date, last: datetime.date | None = None) -> Submission:
        return make_post(
            class_record=offering.class_record,
            plan_kind=Submission.PlanKind.SINGLE,
            plan_key=f"every14:{day.isoformat()}",
            plan_first_starts_on=day,
            plan_last_starts_on=last or day,
        )

    def it_finds_a_post_whose_every_run_is_full_and_no_other():
        day = ahead(30)
        full = run([day], capacity=4)
        ClassOffering.objects.filter(pk=full.pk).update(capacity=0)
        open_ = run([day], "Pebblecrest Glazing", capacity=4)
        post_full, post_open = _post_for(full, day), _post_for(open_, day)
        by_run = make_post(
            class_offering=full, plan_kind=Submission.PlanKind.SINGLE, plan_first_starts_on=day, plan_month=day
        )
        plain = make_post()
        assert rules.full_post_ids([post_full, post_open, by_run, plain]) == {post_full.pk, by_run.pk}
        assert rules.full_post_ids([plain]) == set()

    def it_never_counts_a_flexible_class_or_a_post_with_no_run_left_as_full():
        day = ahead(30)
        flexible = run([day], scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        assert rules.full_post_ids([_post_for(flexible, day)]) == set()
        empty = run([day], "Pebblecrest Glazing")
        gone = _post_for(empty, day + datetime.timedelta(days=3))
        assert rules.full_post_ids([gone]) == set()
        assert rules.no_public_run_ids([gone, _post_for(empty, day)]) == {gone.pk}

    def it_is_not_full_while_one_of_its_runs_has_a_seat():
        day = ahead(30)
        offering = single_days([day, day + datetime.timedelta(days=7)])
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=0)
        assert rules.full_post_ids([_post_for(offering, day, last=day + datetime.timedelta(days=7))]) == set()


@pytest.mark.django_db
def describe_the_caption_naming_the_instructor():
    """Morlock, 2026-12-17: "in the copy of each post, always include the ig handle of instructors" and "make sure
    this doesn't happen again". A class post whose instructor has no handle on file, or whose caption leaves it
    out, waits in the Inbox and cannot be scheduled, so it never reaches Instagram without one."""

    def _instagram(member: Any, value: str, label: str = "Instagram") -> None:
        MemberContact.objects.create(member=member, label=label, value=value, kind=MemberContact.Kind.SOCIAL)

    def _day() -> datetime.date:
        return timezone.localdate() + datetime.timedelta(days=3)

    def it_refuses_to_schedule_a_class_post_whose_instructor_has_no_handle():
        offering = run([ahead(40)])
        teacher = offering.instructor_list[0]
        post = class_post(offering, "month:x", caption=f"Taught by {teacher.public_name}")

        with pytest.raises(SubmissionStatusError, match=teacher.public_name):
            post.schedule(_day(), by=MemberFactory())

        post.refresh_from_db()
        assert post.status == Submission.Status.INBOX

    def it_schedules_once_the_handle_is_on_file_and_in_the_caption():
        offering = run([ahead(40)])
        _instagram(offering.instructor_list[0], "@anjali.makes")
        post = class_post(offering, "month:x", caption="Taught by Anjali (@anjali.makes) · $60")

        post.schedule(_day(), by=MemberFactory())

        assert post.status == Submission.Status.SCHEDULED

    def it_refuses_when_the_handle_was_taken_out_of_the_caption():
        offering = run([ahead(40)])
        _instagram(offering.instructor_list[0], "@anjali.makes")
        post = class_post(offering, "month:x", caption="Taught by Anjali · $60")

        with pytest.raises(SubmissionStatusError, match="@anjali.makes"):
            post.schedule(_day(), by=MemberFactory())

    def it_reads_each_instructors_first_handle_and_names_every_missing_one():
        offering = run([ahead(40)])
        second = InstructorFactory()
        offering.set_instructors([offering.instructor_list[0], second])
        offering = ClassOffering.objects.get(pk=offering.pk)
        first = offering.instructor_list[0]
        _instagram(first, "@anjali.makes")
        _instagram(first, "https://www.instagram.com/anjali.makes/", label="Website")

        assert rules.handle_problems(offering, "With (@anjali.makes).") == [
            f"{person(second.public_name)} has no Instagram handle on file"
        ]
        _instagram(second, "IG @glenforges", label="Social")
        assert rules.handle_problems(offering, "With @anjali.makes") == [
            f"the caption doesn't name {person(second.public_name)} as @glenforges"
        ]
        assert rules.handle_problems(offering, "With @anjali.makes & @GlenForges!") == []

    def it_holds_no_other_kind_of_post():
        assert make_post().instructor_handle_problems() == []


def describe_the_retired_tasks():
    """Kept only so a task the last release queued finishes (#1946); each does nothing."""

    def it_draws_nothing():
        assert tasks.refresh_class_posts.call(1) is None
        assert tasks.redraw_post.call(1) is None
        assert tasks.refresh_all_class_posts.call() is None
        assert tasks.build_month.call("catalog", 2027, 1) is None
        assert tasks.redraw_class_months.call() is None
