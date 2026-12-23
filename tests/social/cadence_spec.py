"""Which posts a class gets, and that refiling never makes a second copy (#1551 part 2: AC2, AC3, AC4, AC10).

A series (one run, sessions on several days) gets one post a month; a class run on single days gets one every
14 days while a date is still ahead. Each post has a key on its class, and any live post of a key (declined
too) stops another. Names are factory strings no changelog could contain (STANDARDS.md section 8).
"""

from __future__ import annotations

import datetime
from typing import Any

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from classes.factories import ClassOfferingFactory, ClassSessionFactory
from classes.models import ClassOffering
from social import class_posts, schedule, uploads
from social.models import Submission
from social.tasks import redraw_post, refresh_class_posts, refresh_every_class
from tests.social.factories import make_post

SINGLES = Submission.objects.filter(plan_kind=Submission.PlanKind.SINGLE)
#: The real gate; tests/social/conftest.py turns it on for every other spec, as production is after the refile.
REAL_CADENCE_LIVE = class_posts.cadence_live

pytestmark = pytest.mark.django_db

S = Submission.Status
TZ = timezone.get_current_timezone()


class _Bucket:
    def __init__(self) -> None:
        self.sizes: dict[str, int] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.sizes[kwargs["Key"]] = len(kwargs["Body"])


@pytest.fixture
def bucket(r2, monkeypatch) -> _Bucket:
    fake = _Bucket()
    monkeypatch.setattr(uploads, "client", lambda: fake)
    return fake


def _at(day: datetime.date, hour: int = 18) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time(hour), tzinfo=TZ)


def _ahead(days: int) -> datetime.date:
    return timezone.localdate() + datetime.timedelta(days=days)


def _run(days: list[datetime.date], title: str = "Glimmerwick Torchcraft", **fields: Any) -> ClassOffering:
    """A published public run with one session on each of ``days``."""
    offering = ClassOfferingFactory(title=title, price_cents=6000, **fields)
    for day in days:
        ClassSessionFactory(class_offering=offering, starts_at=_at(day), ends_at=_at(day, 20))
    ClassOffering.objects.filter(pk=offering.pk).update(status=ClassOffering.Status.PUBLISHED)
    offering.refresh_from_db()
    return offering


def _single_days(days: list[datetime.date], title: str = "Lanternfold Wheel") -> ClassOffering:
    """One class run on each of ``days`` (one run a date, as Split into runs makes them); returns the first run."""
    first = _run([days[0]], title)
    for day in days[1:]:
        rerun = ClassOffering.objects.get(pk=first.pk).duplicate_as_new_run()
        ClassSessionFactory(class_offering=rerun, starts_at=_at(day), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=rerun.pk).update(status=ClassOffering.Status.PUBLISHED)
    return first


def _posts(offering: ClassOffering) -> Any:
    return Submission.objects.filter(class_record=offering.class_record).order_by("plan_post_on", "pk")


def describe_series_cadence():
    """AC2: a series class gets exactly one post a month, naming its sessions."""

    def it_files_one_post_for_a_months_series_naming_every_session(bucket):
        start = _ahead(40)
        days = [start + datetime.timedelta(days=7 * week) for week in range(4)]
        offering = _run(days, scheduling_type=ClassOffering.SchedulingType.SERIES_PACKAGE)
        assert class_posts.keys_for(offering.class_record_id) == [f"month:{start:%Y-%m}"]
        refresh_class_posts.call(offering.class_record_id)
        refresh_class_posts.call(offering.class_record_id)
        [post] = _posts(offering)
        assert (post.plan_key, post.plan_post_on, post.plan_month) == (
            f"month:{start:%Y-%m}",
            None,
            start.replace(day=1),
        )
        built = class_posts.post_for(post)
        assert built is not None and list(built.runs[0].days) == days

    def it_gives_a_series_run_in_each_of_two_months_a_post_each(bucket):
        first = _ahead(40).replace(day=3)
        second = (first + datetime.timedelta(days=35)).replace(day=3)
        offering = _run([first, first + datetime.timedelta(days=1)])
        rerun = ClassOffering.objects.get(pk=offering.pk).duplicate_as_new_run()
        for day in (second, second + datetime.timedelta(days=1)):
            ClassSessionFactory(class_offering=rerun, starts_at=_at(day), ends_at=_at(day, 20))
        ClassOffering.objects.filter(pk=rerun.pk).update(status=ClassOffering.Status.PUBLISHED)
        assert class_posts.keys_for(offering.class_record_id) == [f"month:{first:%Y-%m}", f"month:{second:%Y-%m}"]


def describe_every_14_days():
    """AC3: a class run on single days gets a post every 14 days while a date is ahead, naming the dates ahead."""

    def it_files_a_post_every_14_days_naming_the_dates_still_ahead(bucket):
        first = _ahead(40)
        days = [first + datetime.timedelta(days=7 * week) for week in range(5)]
        offering = _single_days(days)
        post_days = [first - datetime.timedelta(days=10) + datetime.timedelta(days=14 * k) for k in range(3)]
        assert class_posts.keys_for(offering.class_record_id) == [f"every14:{day.isoformat()}" for day in post_days]
        refresh_class_posts.call(offering.class_record_id)
        posts = list(_posts(offering))
        assert [p.plan_post_on for p in posts] == post_days
        assert [p.suggested_day for p in posts] == post_days
        named = [[run.days[0] for run in class_posts.post_for(p).runs] for p in posts]  # type: ignore[union-attr]
        assert named == [days, [d for d in days if d > post_days[1]], [d for d in days if d > post_days[2]]]

    def it_boosts_each_post_only_until_the_next_goes_up(bucket):
        first = _ahead(40)
        offering = _single_days([first + datetime.timedelta(days=7 * week) for week in range(5)])
        refresh_class_posts.call(offering.class_record_id)
        posts = list(_posts(offering))
        for post, after in zip(posts, posts[1:], strict=False):
            assert post.boost_ends_on is not None and post.boost_ends_on < after.boost_starts_on

    def it_keeps_its_post_days_as_the_dates_pass_and_stops_when_none_is_ahead():
        first = _ahead(40)
        days = [first + datetime.timedelta(days=7 * week) for week in range(5)]
        record = _single_days(days).class_record
        now = {p.key for p in class_posts.periods(record)}
        later = {p.key for p in class_posts.periods(record, today=days[2])}
        assert later and later <= now
        assert class_posts.periods(record, today=days[-1] + datetime.timedelta(days=1)) == []

    def it_gives_a_class_with_one_date_one_post_on_the_usual_day(bucket):
        day = _ahead(40)
        offering = _run([day])
        refresh_class_posts.call(offering.class_record_id)
        [post] = _posts(offering)
        assert post.plan_post_on == day - datetime.timedelta(days=schedule.SINGLE_CLASS_LEAD_DAYS)
        assert post.ideal_plan() == schedule.repeat_plan(post.plan_post_on, day, post.plan_registration_closes_at)

    def it_files_only_posts_whose_14_days_are_not_over():
        first = _ahead(5)
        record = _single_days([first + datetime.timedelta(days=7 * week) for week in range(6)]).class_record
        keys = class_posts.keys_for(record.pk)
        assert all(
            datetime.date.fromisoformat(key.split(":")[1]) + datetime.timedelta(days=13) >= timezone.localdate()
            for key in keys
        )


def describe_never_a_second_copy():
    """AC4: a post that exists, is scheduled, posted or declined is never filed again."""

    def it_files_nothing_new_after_a_post_is_declined_and_the_class_saved(bucket):
        # Sushi Set, December: declined, then any save to the class (which queues this refresh) filed a copy (#38).
        day = _ahead(40)
        offering = _run([day], "Pebblecrest Sushi Set")
        refresh_class_posts.call(offering.class_record_id)
        [post] = _posts(offering)
        Submission.objects.filter(pk=post.pk).update(status=S.DECLINED)
        refresh_class_posts.call(offering.class_record_id)
        assert list(SINGLES.all()) == [post]
        assert class_posts.file_post(offering.class_record_id, post.plan_key) == "declined, left alone"

    @pytest.mark.parametrize("status", [S.SCHEDULED, S.POSTED, S.INBOX])
    def it_files_no_copy_beside_a_post_in_any_other_state(bucket, status):
        day = _ahead(40)
        offering = _run([day])
        refresh_class_posts.call(offering.class_record_id)
        SINGLES.update(status=status, scheduled_for=day - datetime.timedelta(days=10))
        refresh_class_posts.call(offering.class_record_id)
        assert SINGLES.count() == 1

    def it_files_no_copy_beside_a_declined_post_filed_before_keys(bucket):
        # The real Sushi Set row: filed by month before keys existed (no class link, no key), then declined.
        day = _ahead(40).replace(day=10)
        offering = _run([day, day + datetime.timedelta(days=1)], "Pebblecrest Sushi Set")
        declined = make_post(
            class_offering=offering,
            plan_kind=Submission.PlanKind.SINGLE,
            plan_month=day.replace(day=1),
            plan_first_starts_on=day,
            status=S.DECLINED,
        )
        assert declined.post_key == f"month:{day:%Y-%m}" and declined.class_record_id is None
        refresh_class_posts.call(offering.class_record_id)
        assert list(SINGLES.all()) == [declined]

    def it_holds_one_live_post_per_class_and_key_in_the_database():
        offering = ClassOfferingFactory()
        record = offering.class_record
        make_post(class_record=record, plan_key="every14:2031-01-01", status=S.DECLINED)
        with pytest.raises(IntegrityError), transaction.atomic():
            make_post(class_record=record, plan_key="every14:2031-01-01")
        gone = make_post(class_record=record, plan_key="every14:2031-02-01")
        gone.delete_softly()
        make_post(class_record=record, plan_key="every14:2031-02-01")
        make_post(class_record=record, plan_key="")
        make_post(class_record=record, plan_key="")

    def it_treats_a_post_another_refresh_filed_a_moment_ago_as_filed(bucket, monkeypatch):
        day = _ahead(40)
        offering = _run([day])
        [key] = class_posts.keys_for(offering.class_record_id)
        class_posts.file_post(offering.class_record_id, key)
        monkeypatch.setattr(class_posts, "_live_posts", lambda record: [])
        assert class_posts.file_post(offering.class_record_id, key) == "filed by another refresh"
        assert Submission.objects.count() == 1

    def it_leaves_an_imported_post_as_it_was_made(bucket):
        day = _ahead(40)
        offering = _run([day])
        [key] = class_posts.keys_for(offering.class_record_id)
        imported = make_post(class_record=offering.class_record, plan_kind=Submission.PlanKind.SINGLE, plan_key=key)
        assert class_posts.file_post(offering.class_record_id, key) == "imported, left as made"
        assert list(Submission.objects.all()) == [imported]


def describe_posts_filed_by_month_before_the_cadence():
    """A class now posted every 14 days may still have a post filed by month (#1551 Prod refile, step 3)."""

    def _legacy(offering: ClassOffering, day: datetime.date, status: str) -> Submission:
        return make_post(
            class_offering=offering,
            plan_kind=Submission.PlanKind.SINGLE,
            plan_month=day.replace(day=1),
            plan_first_starts_on=day,
            status=status,
            scheduled_for=day - datetime.timedelta(days=10) if status != S.INBOX else None,
        )

    def it_files_no_repeat_into_a_month_a_scheduled_or_declined_one_covers(bucket):
        day = _ahead(40).replace(day=10)
        offering = _single_days([day, day + datetime.timedelta(days=7)])
        cover = _legacy(offering, day, S.SCHEDULED)
        [key, *_rest] = class_posts.keys_for(offering.class_record_id)
        assert class_posts.file_post(offering.class_record_id, key) == f"covered by post {cover.pk}"
        assert class_posts.file_post(offering.class_record_id, cover.post_key) == "covers its month, left alone"
        cover.refresh_from_db()
        assert cover.deleted_at is None and cover.status == S.SCHEDULED

    def it_takes_down_an_inbox_one_and_files_the_repeats(bucket):
        day = _ahead(40).replace(day=10)
        offering = _single_days([day, day + datetime.timedelta(days=7)])
        old = _legacy(offering, day, S.INBOX)
        refresh_class_posts.call(offering.class_record_id)
        old.refresh_from_db()
        assert old.deleted_at is not None
        assert SINGLES.count() >= 1 and all(post.plan_key.startswith("every14:") for post in SINGLES.all())

    def it_redraws_a_series_one_under_its_month_and_gives_it_its_key(bucket):
        day = _ahead(40).replace(day=10)
        offering = _run([day, day + datetime.timedelta(days=1)])
        old = _legacy(offering, day, S.INBOX)
        assert class_posts.file_post(offering.class_record_id, old.post_key) == "updated"
        old.refresh_from_db()
        assert (old.class_record_id, old.plan_key) == (offering.class_record_id, f"month:{day:%Y-%m}")


def describe_full_posts():
    """AC10: a class post whose every advertised run is full (``class_posts.full_post_ids``)."""

    def _post_for(offering: ClassOffering, day: datetime.date, last: datetime.date | None = None) -> Submission:
        return make_post(
            class_record=offering.class_record,
            plan_kind=Submission.PlanKind.SINGLE,
            plan_key=f"every14:{day.isoformat()}",
            plan_first_starts_on=day,
            plan_last_starts_on=last or day,
        )

    def it_finds_a_post_whose_every_run_is_full_and_no_other():
        day = _ahead(30)
        full = _run([day], capacity=4)
        ClassOffering.objects.filter(pk=full.pk).update(capacity=0)
        open_ = _run([day], "Pebblecrest Glazing", capacity=4)
        post_full, post_open = _post_for(full, day), _post_for(open_, day)
        by_run = make_post(
            class_offering=full, plan_kind=Submission.PlanKind.SINGLE, plan_first_starts_on=day, plan_month=day
        )
        plain = make_post()
        found = class_posts.full_post_ids([post_full, post_open, by_run, plain])
        assert found == {post_full.pk, by_run.pk}
        assert class_posts.full_post_ids([plain]) == set()

    def it_never_counts_a_flexible_class_or_a_post_with_no_run_left_as_full():
        day = _ahead(30)
        flexible = _run([day], scheduling_model=ClassOffering.SchedulingModel.FLEXIBLE)
        assert class_posts.full_post_ids([_post_for(flexible, day)]) == set()
        empty = _run([day], "Pebblecrest Glazing")
        assert class_posts.full_post_ids([_post_for(empty, day + datetime.timedelta(days=3))]) == set()

    def it_is_not_full_while_one_of_its_runs_has_a_seat():
        day = _ahead(30)
        offering = _single_days([day, day + datetime.timedelta(days=7)])
        ClassOffering.objects.filter(pk=offering.pk).update(capacity=0)
        post = _post_for(offering, day, last=day + datetime.timedelta(days=7))
        assert class_posts.full_post_ids([post]) == set()


def describe_redraw_after_publishing():
    """A post a refresh skipped while it was publishing is redrawn once the run lets it go (#1551 follow-up)."""

    def it_redraws_a_class_post_by_its_key(bucket):
        day = _ahead(40)
        offering = _run([day])
        refresh_class_posts.call(offering.class_record_id)
        [post] = _posts(offering)
        ClassOffering.objects.filter(pk=offering.pk).update(price_cents=9900)
        redraw_post.call(post.pk)
        post.refresh_from_db()
        assert "$99" in post.caption

    def it_redraws_a_catalog_by_its_month(bucket, monkeypatch):
        month = _ahead(40).replace(day=1)
        catalog = make_post(plan_kind=Submission.PlanKind.CATALOG, plan_month=month)
        seen: list[tuple[int, int]] = []
        monkeypatch.setattr(class_posts, "file_catalog", lambda year, m: seen.append((year, m)) or "updated")
        redraw_post.call(catalog.pk)
        assert seen == [(month.year, month.month)]

    def it_does_nothing_for_a_post_gone_another_kind_or_no_bucket(bucket, monkeypatch, settings):
        monkeypatch.setattr(class_posts, "file_post", lambda *a: pytest.fail("nothing to redraw"))
        monkeypatch.setattr(class_posts, "file_catalog", lambda *a: pytest.fail("nothing to redraw"))
        redraw_post.call(999_999)
        member_post = make_post()
        redraw_post.call(member_post.pk)
        gone = make_post(plan_kind=Submission.PlanKind.CATALOG, plan_month=_ahead(40).replace(day=1))
        gone.delete_softly()
        redraw_post.call(gone.pk)
        settings.SOCIAL_R2_BUCKET_NAME = ""
        redraw_post.call(make_post(plan_kind=Submission.PlanKind.CATALOG, plan_month=_ahead(40).replace(day=1)).pk)


def describe_the_daily_refresh():
    def it_refreshes_every_class_with_a_public_date_ahead(bucket, monkeypatch):
        ahead = _run([_ahead(20)])
        _run([_ahead(-20)], "Pebblecrest Glazing")
        private = _run([_ahead(20)], "Lanternfold Wheel")
        ClassOffering.objects.filter(pk=private.pk).update(is_private=True)
        from social import tasks

        refreshed: list[int] = []
        monkeypatch.setattr(tasks, "_refresh_class", lambda record_id: refreshed.append(record_id) or set())
        lines = refresh_every_class()
        assert [line for line in lines if line.startswith("class ")] == [f"class {ahead.class_record_id}: refreshed"]
        assert refreshed == [ahead.class_record_id]

    def it_says_so_while_the_bucket_is_not_set(settings):
        settings.SOCIAL_R2_BUCKET_NAME = ""
        assert refresh_every_class() == ["the social bucket is not set up"]

    def it_is_the_refresh_class_posts_command(bucket, monkeypatch):
        from io import StringIO

        from django.core.management import call_command

        from social import tasks

        monkeypatch.setattr(tasks, "refresh_every_class", lambda: ["class 7: refreshed"])
        out = StringIO()
        call_command("refresh_class_posts", stdout=out)
        assert out.getvalue() == "  class 7: refreshed\n"


def describe_reading_a_filed_post_back():
    """``post_for`` and ``post_key`` read a post's class and key, for posts filed before keys too."""

    def it_reads_a_post_filed_before_keys_through_its_run():
        day = _ahead(40).replace(day=10)
        offering = _run([day, day + datetime.timedelta(days=1)])
        legacy = make_post(class_offering=offering, plan_kind=Submission.PlanKind.SINGLE, plan_month=day.replace(day=1))
        built = class_posts.post_for(legacy)
        assert built is not None and built.runs[0].days[0] == day

    def it_reads_nothing_for_a_members_own_post():
        post = make_post()
        assert (post.post_key, class_posts.post_for(post)) == ("", None)


def describe_before_the_refile_has_run():
    """The new cadence stays off until ``refile_class_posts --apply`` has run once (#1570 review): until then a
    refresh files nothing new and takes nothing down; it only redraws a post its period still has."""

    @pytest.fixture
    def gate_off(monkeypatch) -> None:
        monkeypatch.setattr(class_posts, "cadence_live", REAL_CADENCE_LIVE)

    def it_files_nothing_beside_an_import_and_takes_no_inbox_post_down(bucket, gate_off):
        day = _ahead(40).replace(day=10)
        offering = _single_days([day, day + datetime.timedelta(days=7)], "Springfold Dog Portraits")
        imported = make_post(
            plan_kind=Submission.PlanKind.SINGLE,
            plan_first_starts_on=day,
            caption="Springfold Dog Portraits",
            status=S.SCHEDULED,
            scheduled_for=day - datetime.timedelta(days=10),
        )
        legacy = make_post(class_offering=offering, plan_kind=Submission.PlanKind.SINGLE, plan_month=day.replace(day=1))
        refresh_class_posts.call(offering.class_record_id)
        assert set(SINGLES.all()) == {imported, legacy}
        legacy.refresh_from_db()
        assert legacy.deleted_at is None

    def it_still_redraws_a_post_its_period_has(bucket, gate_off):
        day = _ahead(40).replace(day=10)
        offering = _run([day, day + datetime.timedelta(days=1)])
        legacy = make_post(class_offering=offering, plan_kind=Submission.PlanKind.SINGLE, plan_month=day.replace(day=1))
        assert class_posts.file_post(offering.class_record_id, legacy.post_key) == "updated"

    def it_turns_on_once_the_refile_is_applied(bucket, gate_off, monkeypatch):
        from io import StringIO

        from django.core.management import call_command

        from social import tasks
        from social.models import SocialSettings

        monkeypatch.setattr(tasks, "refresh_every_class", lambda: [])
        offering = _run([_ahead(40)])
        assert not class_posts.cadence_live()
        assert class_posts.file_post(offering.class_record_id, class_posts.keys_for(offering.class_record_id)[0]) == (
            "cadence not live yet, not filed"
        )
        call_command("refile_class_posts", "--apply", stdout=StringIO())
        assert class_posts.cadence_live() and SocialSettings.current().cadence_live_since is not None
        refresh_class_posts.call(offering.class_record_id)
        assert SINGLES.count() == 1


def describe_a_run_of_every_class():
    """One bad class never stops the daily refresh, and each open catalog is drawn once (#1570 review)."""

    def it_logs_a_class_that_breaks_and_goes_on(bucket, monkeypatch):
        from social import tasks

        broken, fine = _run([_ahead(20)]), _run([_ahead(21)], "Pebblecrest Glazing")
        done: list[int] = []

        def refresh(record_id: int) -> set[tuple[int, int]]:
            if record_id == broken.class_record_id:
                raise OSError("the photo is gone")
            done.append(record_id)
            return set()

        monkeypatch.setattr(tasks, "_refresh_class", refresh)
        lines = refresh_every_class()
        assert f"class {broken.class_record_id}: failed (OSError: the photo is gone)" in lines
        assert f"class {fine.class_record_id}: refreshed" in lines and done == [fine.class_record_id]

    def it_draws_each_catalog_once_at_the_end(bucket, monkeypatch):

        month = _ahead(40).replace(day=10)
        _run([month]), _run([month + datetime.timedelta(days=1)], "Pebblecrest Glazing")
        drawn: list[tuple[int, int]] = []
        monkeypatch.setattr(class_posts, "file_catalog", lambda year, m: drawn.append((year, m)) or "updated")
        refresh_every_class()
        assert drawn.count((month.year, month.month)) == 1

    def it_builds_each_months_newsletter_once_after_every_class(bucket, monkeypatch):
        # Per class, every newsletter of its months loaded every photo again and ran out of memory (2026-12-10).
        from social import newsletter

        month = _ahead(40).replace(day=10)
        _run([month]), _run([month + datetime.timedelta(days=1)], "Pebblecrest Glazing")
        built: list[tuple[int, int]] = []
        monkeypatch.setattr(newsletter, "build", lambda year, m: built.append((year, m)) or "built")
        lines = refresh_every_class()
        assert built.count((month.year, month.month)) == 1
        assert f"newsletter {month:%Y-%m}: built" in lines

    def it_logs_a_newsletter_that_breaks_and_goes_on(bucket, monkeypatch):
        from social import newsletter

        month = _ahead(40).replace(day=10)
        _run([month])

        def broken(year: int, m: int) -> str:
            raise OSError("the bucket said no")

        monkeypatch.setattr(newsletter, "build", broken)
        lines = refresh_every_class()
        assert f"newsletter {month:%Y-%m}: failed (OSError: the bucket said no)" in lines
        assert any(line.startswith(f"catalog {month:%Y-%m}:") for line in lines)

    def it_logs_a_catalog_that_breaks_and_goes_on(bucket, monkeypatch):
        month = _ahead(40).replace(day=10)
        _run([month])

        def broken(year: int, m: int) -> str:
            raise OSError("the bucket said no")

        monkeypatch.setattr(class_posts, "file_catalog", broken)
        assert f"catalog {month:%Y-%m}: failed (OSError: the bucket said no)" in refresh_every_class()


def describe_a_redraw_another_post_holds_the_key_of():
    def it_says_so_rather_than_fail(bucket):
        day = _ahead(40).replace(day=10)
        offering = _run([day, day + datetime.timedelta(days=1)])
        key = f"month:{day:%Y-%m}"
        make_post(
            class_record=offering.class_record, plan_kind=Submission.PlanKind.SINGLE, plan_key=key, status=S.DECLINED
        )
        legacy = make_post(class_offering=offering, plan_kind=Submission.PlanKind.SINGLE, plan_month=day.replace(day=1))
        assert class_posts.file_post(offering.class_record_id, key) == "another post holds this key"
        legacy.refresh_from_db()
        assert legacy.plan_key == ""


def describe_a_key_with_nothing_behind_it():
    def it_does_nothing():
        offering = _run([_ahead(40)])
        assert class_posts.file_post(offering.class_record_id, "month:2001-01") == "nothing to do"
        assert SINGLES.count() == 0


def describe_a_cancelled_class_before_the_refile():
    """The flag holds back only the new cadence: a post whose class has no public run left in its month still
    comes off the calendar as it always did (#1570 review)."""

    @pytest.fixture
    def gate_off(monkeypatch) -> None:
        monkeypatch.setattr(class_posts, "cadence_live", REAL_CADENCE_LIVE)

    @pytest.mark.parametrize("status", [ClassOffering.Status.CANCELLED, ClassOffering.Status.DRAFT])
    def it_takes_the_scheduled_post_down(bucket, gate_off, status):
        day = _ahead(40).replace(day=10)
        offering = _run([day])
        post = make_post(
            class_offering=offering,
            plan_kind=Submission.PlanKind.SINGLE,
            plan_month=day.replace(day=1),
            plan_first_starts_on=day,
            status=S.SCHEDULED,
            scheduled_for=day - datetime.timedelta(days=10),
        )
        ClassOffering.objects.filter(pk=offering.pk).update(status=status)
        refresh_class_posts.call(offering.class_record_id)
        post.refresh_from_db()
        assert post.deleted_at is not None


def describe_a_class_save():
    """A class save redraws that class's posts only; the months' newsletters and catalogs are one queued task,
    never queued twice while it waits (#1647: per save month redraws held the one worker for hours)."""

    @pytest.fixture
    def months_drawn(monkeypatch) -> list[tuple[int, int]]:
        """Every month a newsletter or catalog was drawn for. A raise would not do: the immediate backend
        records a task's exception as its result instead of raising it."""
        from social import newsletter

        drawn: list[tuple[int, int]] = []
        monkeypatch.setattr(newsletter, "build", lambda year, m: drawn.append((year, m)) or "built")
        monkeypatch.setattr(class_posts, "file_catalog", lambda year, m: drawn.append((year, m)) or "updated")
        return drawn

    def it_files_only_that_classs_posts_and_queues_the_month_redraw(bucket, monkeypatch, months_drawn):
        from core import tasks as core_tasks
        from social.tasks import redraw_class_months

        day = _ahead(40)
        saved, other = _run([day]), _run([day + datetime.timedelta(days=1)], "Pebblecrest Glazing")
        queued: list[object] = []
        monkeypatch.setattr(core_tasks, "enqueue_unless_waiting", queued.append)

        refresh_class_posts.call(saved.class_record_id)

        assert _posts(saved).exists() and not _posts(other).exists()
        assert queued == [redraw_class_months]
        assert months_drawn == []

    def it_adds_no_month_redraw_while_one_waits(bucket, months_drawn):
        from django_tasks_db.models import DBTaskResult

        from social.tasks import redraw_class_months

        DBTaskResult.objects.create(
            task_path=redraw_class_months.module_path, args_kwargs={"args": [], "kwargs": {}}, backend_name="default"
        )
        day = _ahead(40)
        first, second = _run([day]), _run([day], "Pebblecrest Glazing")

        refresh_class_posts.call(first.class_record_id)
        refresh_class_posts.call(second.class_record_id)

        assert DBTaskResult.objects.filter(task_path=redraw_class_months.module_path).count() == 1
        assert _posts(first).exists() and _posts(second).exists()
        assert months_drawn == []  # the waiting run draws them; under test a queued one would run at once


def describe_the_month_redraw():
    """``redraw_class_months``: every month with a public class ahead and every open catalog, each once (#1647)."""

    def it_draws_each_month_with_a_public_class_ahead_and_every_open_catalog_once(bucket, monkeypatch):
        from social import newsletter
        from social.tasks import redraw_class_months

        month = _ahead(40).replace(day=10)
        _run([month]), _run([month + datetime.timedelta(days=1)], "Pebblecrest Glazing")
        hidden = _run([_ahead(100)], "Lanternfold Wheel")
        ClassOffering.objects.filter(pk=hidden.pk).update(is_private=True)
        _run([_ahead(-40)], "Cindermoss Enamel")
        emptied = _ahead(70).replace(day=1)
        make_post(plan_kind=Submission.PlanKind.CATALOG, plan_month=emptied)
        built: list[tuple[int, int]] = []
        drawn: list[tuple[int, int]] = []
        monkeypatch.setattr(newsletter, "build", lambda year, m: built.append((year, m)) or "built")
        monkeypatch.setattr(class_posts, "file_catalog", lambda year, m: drawn.append((year, m)) or "updated")

        redraw_class_months.call()

        assert built == [(month.year, month.month)]
        assert drawn == sorted({(month.year, month.month), (emptied.year, emptied.month)})

    def it_does_nothing_while_the_social_bucket_is_not_set_up(settings, monkeypatch):
        from social import newsletter
        from social.tasks import redraw_class_months

        settings.SOCIAL_R2_BUCKET_NAME = ""
        _run([_ahead(40)])
        built: list[tuple[int, int]] = []
        monkeypatch.setattr(newsletter, "build", lambda year, m: built.append((year, m)) or "built")

        redraw_class_months.call()

        assert built == []


def describe_redrawing_the_months():
    def it_frees_memory_after_each_month_it_draws(monkeypatch):
        # One run drew every month's newsletter and catalog in a single 512 MiB worker (2026-12-23).
        from social import newsletter, tasks

        monkeypatch.setattr(newsletter, "build", lambda year, month: "built")
        monkeypatch.setattr(class_posts, "file_catalog", lambda year, month: "skipped")
        monkeypatch.setattr(class_posts, "open_catalog_months", lambda: set())
        freed: list[str] = []
        monkeypatch.setattr(tasks, "release_memory", lambda: freed.append("freed"))

        lines = tasks._redraw_months({(2027, 1), (2027, 2)})

        assert len(lines) == 4 and freed == ["freed"] * 4  # after each newsletter and each catalog
